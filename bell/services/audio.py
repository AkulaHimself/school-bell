"""Живое вещание: RTP-поток голоса диспетчера и потоковые джинглы (PROTOCOL §5.7 и §9).

Голос идёт браузер → WebSocket (PCM 20 мс) → RTP/UDP → контроллер. Джинглы
декодируются ffmpeg'ом из аудиотеки и отправляются тем же способом, поэтому
в эфир можно запустить любой файл — даже не поместившийся в кэш контроллера.

Одновременно в эфире ровно одна сессия: на контроллере один ЦАП.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import struct
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable

from ..config import Settings
from ..security import new_audio_session
from ..services.settings_store import SettingsStore
from ..services.state import EventBus, RuntimeState
from ..util import dt_to_iso, fmt_duration_ms
from .commands import CommandService, Target
from .journal import Journal
from .media import MediaService

log = logging.getLogger("bell.broadcast")

FRAME_MS = 20
BURST_FRAMES = 5          # первые кадры уходят подряд — быстрое заполнение буфера контроллера
TAIL_DELAY = 0.35         # пауза перед audio off, чтобы контроллер проиграл буфер
RESYNC_GAP = 1.0          # пауза потока, после которой сессию объявляем заново
LEAD_DELAY = 0.05         # команда audio on должна дойти до контроллеров раньше пакетов
MAX_STREAM_BYTES = 12 * 1024 * 1024
RTP_PAYLOAD_TYPE = 96


class BroadcastBusy(Exception):
    """В эфире уже кто-то есть."""


def rtp_packet(seq: int, timestamp: int, ssrc: int, payload: bytes) -> bytes:
    """Заголовок RTP v2 (12 байт) + полезная нагрузка."""
    return struct.pack("!BBHII", 0x80, RTP_PAYLOAD_TYPE, seq & 0xFFFF,
                       timestamp & 0xFFFFFFFF, ssrc) + payload


def iter_frames(pcm: bytes, frame_bytes: int) -> list[bytes]:
    """Нарезает PCM на кадры по 20 мс; неполный остаток отбрасывается."""
    return [pcm[i:i + frame_bytes] for i in range(0, len(pcm) - frame_bytes + 1, frame_bytes)]


async def sleep_until(target_time: float) -> None:
    delay = target_time - asyncio.get_running_loop().time()
    if delay > 0:
        await asyncio.sleep(delay)


class RtpStreamer:
    """Владеет UDP-сокетом сервера: unicast — каждому корпусу, multicast — в группу."""

    def __init__(self, env: Settings, store: SettingsStore) -> None:
        self.env = env
        self.store = store
        self._sock: socket.socket | None = None

    async def _socket(self) -> socket.socket:
        if self._sock is None:
            stream = self.store.get("stream")
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setblocking(False)
            if stream["mode"] == "multicast":
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, int(stream["ttl"]))
                if self.env.multicast_if:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                    socket.inet_aton(self.env.multicast_if))
            # исходный порт произвольный: номер порта контроллера (stream.port) остаётся свободным
            sock.bind(("0.0.0.0", 0))
            self._sock = sock
        return self._sock

    async def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    async def send(self, destinations: list[tuple[str, int]], packet: bytes) -> None:
        loop = asyncio.get_running_loop()
        sock = await self._socket()
        for address in destinations:
            await loop.sock_sendto(sock, packet, address)


@dataclass
class LiveSession:
    session: str
    ssrc: int
    rate: int
    user: dict
    targets: list[Target]                  # корпуса, которым отправлена команда audio on
    destinations: list[tuple[str, int]]
    chime_pcm: bytes | None = None
    chime_title: str | None = None
    frames: int = 0
    started: float = field(default_factory=time.monotonic)

    @property
    def names(self) -> list[str]:
        return [t.name for t in self.targets]


@dataclass
class JingleSession:
    session: str
    ssrc: int
    rate: int
    title: str
    user: dict
    targets: list[Target]
    destinations: list[tuple[str, int]]
    duration_ms: int
    started_at: str

    @property
    def names(self) -> list[str]:
        return [t.name for t in self.targets]


class BroadcastService:
    def __init__(self, env: Settings, store: SettingsStore, state: RuntimeState,
                 commands: CommandService, journal: Journal, events: EventBus,
                 media: MediaService, streamer: RtpStreamer) -> None:
        self.env = env
        self.store = store
        self.state = state
        self.commands = commands
        self.journal = journal
        self.events = events
        self.media = media
        self.streamer = streamer
        self.live: LiveSession | None = None
        self.jingle: JingleSession | None = None
        self._jingle_task: asyncio.Task | None = None
        self._jingle_stop: asyncio.Event | None = None

    # --- адресаты ---------------------------------------------------------------

    def destinations(self, targets: list[Target]) -> tuple[list[tuple[str, int]], list[Target]]:
        """Куда слать пакеты и какие корпуса остались без адреса (нет IP)."""
        stream = self.store.get("stream")
        port = int(stream["port"])
        if stream["mode"] == "multicast":
            return [(stream["group"], port)], []
        dests, skipped = [], []
        for target in targets:
            node = self.state.nodes.get(target.node_id)
            reported = node.status.get("ip") if node and node.status else None
            ip = reported or target.ip        # контроллер сам сообщил адрес — ему и верим
            if ip:
                dests.append((ip, port))
            else:
                skipped.append(target)
        return dests, skipped

    def _publish(self) -> None:
        status = self.status()
        self.state.broadcast = status if status["live"] or status["jingle"] else None
        self.events.publish("broadcast", self.state.broadcast)

    # --- живое вещание ----------------------------------------------------------

    async def start_live(self, user: dict, targets: list[Target], chime: tuple[bytes, str] | None = None) -> LiveSession:
        """Захватывает эфир: предыдущее вещание снимается, джингл останавливается."""
        if self.live is not None:
            previous, self.live = self.live, None
            await self.commands.audio_off(previous.targets, previous.session)
            await self._log_stop(previous, "заменено новым вещанием")
        await self.stop_jingle()
        if self.jingle is not None:
            raise BroadcastBusy("Не удалось остановить предыдущий джингл")

        session_id, ssrc = new_audio_session()
        rate = int(self.store.get("media", "sample_rate"))
        result = await self.commands.audio_on(targets, session_id, rate, ssrc)
        dests, _skipped = self.destinations(list(result.delivered))
        live = LiveSession(
            session=session_id, ssrc=ssrc, rate=rate, user=user, targets=list(result.delivered),
            destinations=dests,
            chime_pcm=chime[0] if chime else None, chime_title=chime[1] if chime else None,
        )
        self.live = live
        self._publish()
        await self.journal.emit(
            category="broadcast", event="broadcast.start", user_id=user.get("id"),
            message=f"{user.get('name')} начал(а) живое вещание: " + self.describe(result)
                    + (f"; сначала прозвучит «{live.chime_title}»" if chime else ""),
            details={"session": session_id, **result.to_dict()},
        )
        return live

    async def pump_live(self, live: LiveSession, inbound: AsyncIterator[tuple[str, bytes | str]],
                        say: Callable[[dict], Awaitable[None]]) -> int:
        """Качает поток, пока открыт WebSocket. Кадр = 20 мс PCM s16le."""
        loop = asyncio.get_running_loop()
        step = live.rate // 50
        frame_bytes = step * 2
        seq = 0
        timestamp = 0

        async def push(frame: bytes) -> None:
            nonlocal seq, timestamp
            await self.streamer.send(live.destinations, rtp_packet(seq, timestamp, live.ssrc, frame))
            seq += 1
            timestamp += step
            live.frames += 1

        try:
            # контроллер открывает сессию по MQTT-команде: пакетам нельзя её обогнать
            lead = loop.time() + LEAD_DELAY
            if live.chime_pcm:
                await self._stream_pcm(live.chime_pcm, live, push, say, lead)
            await say({"type": "stage", "stage": "live", "rate": live.rate, "frame_ms": FRAME_MS})
            last_sent = loop.time()
            due = lead                                  # идеальный момент отправки следующего кадра
            frame_s = FRAME_MS / 1000.0
            carry = b""
            async for kind, data in inbound:
                if kind != "bytes":
                    continue
                carry += data
                while len(carry) >= frame_bytes:
                    now = loop.time()
                    if now - last_sent > RESYNC_GAP:
                        # контроллер останавливает сессию после 1,5 с тишины — объявляем заново
                        await self.commands.audio_on(live.targets, live.session, live.rate, live.ssrc)
                        lead = loop.time() + LEAD_DELAY
                        await say({"type": "stage", "stage": "live", "rate": live.rate, "frame_ms": FRAME_MS})
                    # залп кадров (пользователь заговорил, пока буфер копился) не заваливает
                    # джиттер-буфер контроллера: впереди реального времени не более BURST_FRAMES кадров
                    due = max(due + frame_s, lead)
                    wait = max(due - (BURST_FRAMES - 1) * frame_s, lead) - now
                    if wait > 0:
                        await asyncio.sleep(wait)
                    await push(carry[:frame_bytes])
                    carry = carry[frame_bytes:]
                    last_sent = loop.time()
        finally:
            await asyncio.sleep(TAIL_DELAY)       # хвост должен прозвучать полностью
            await self.commands.audio_off(live.targets, live.session)
        return live.frames

    async def _stream_pcm(self, pcm: bytes, live: LiveSession, push: Callable[[bytes], Awaitable[None]],
                          say: Callable[[dict], Awaitable[None]], start_at: float) -> None:
        """Джингл перед живым эфиром: гонг «Внимание!» и только затем микрофон."""
        started = max(start_at, asyncio.get_running_loop().time())
        await say({"type": "stage", "stage": "chime", "title": live.chime_title,
                   "duration_ms": int(len(pcm) / 2 / live.rate * 1000)})
        for i, frame in enumerate(iter_frames(pcm, live.rate // 50 * 2)):
            await push(frame)
            if i >= BURST_FRAMES - 1:
                await sleep_until(started + (i - BURST_FRAMES + 2) * FRAME_MS / 1000.0)

    async def end_live(self, live: LiveSession, note: str | None = None) -> None:
        if self.live is live:
            self.live = None
        self._publish()
        await self._log_stop(live, note)

    async def _log_stop(self, live: LiveSession, note: str | None) -> None:
        seconds = time.monotonic() - live.started
        await self.journal.emit(
            category="broadcast", event="broadcast.stop", user_id=live.user.get("id"),
            level="warning" if note else "info",
            message=f"Вещание {live.user.get('name')} завершено: {seconds:.0f} с, "
                    f"{live.frames} кадров, корпуса: {', '.join(live.names) or '—'}"
                    + (f" ({note})" if note else ""),
        )

    # --- джинглы ----------------------------------------------------------------

    async def play_jingle(self, user: dict, sound, targets: list[Target]) -> dict:
        # микрофон могли закрыть за миг до нажатия — даём сессии корректно завершиться
        for _ in range(20):
            if self.live is None:
                break
            await asyncio.sleep(0.05)
        if self.live is not None:
            raise BroadcastBusy("Идёт живое вещание — сначала завершите его")
        await self.stop_jingle()
        source = self.media.source_path(sound)
        if not source.is_file():
            raise FileNotFoundError("Файл звука не найден на сервере")
        pcm = await self.media.decode_pcm(source, sound.trim_start, sound.trim_end)
        if len(pcm) > MAX_STREAM_BYTES:
            raise BroadcastBusy("Файл слишком длинный для потокового воспроизведения")
        end = sound.trim_end if sound.trim_end is not None else sound.source_duration
        duration_ms = max(0, end - sound.trim_start)

        rate = int(self.store.get("media", "sample_rate"))
        session_id, ssrc = new_audio_session()
        result = await self.commands.audio_on(targets, session_id, rate, ssrc)
        dests, no_ip = self.destinations(list(result.delivered))
        jingle = JingleSession(
            session=session_id, ssrc=ssrc, rate=rate, title=sound.title, user=user,
            targets=list(result.delivered), destinations=dests, duration_ms=duration_ms,
            started_at=dt_to_iso(self.state.now(), self.store.tz),
        )
        stop = asyncio.Event()
        self.jingle = jingle
        self._jingle_stop = stop
        self._publish()
        await self.journal.emit(
            category="broadcast", event="broadcast.jingle", user_id=user.get("id"),
            message=f"Джингл «{sound.title}» ({fmt_duration_ms(duration_ms)}) в эфир: " + self.describe(result),
            details={"sound_id": sound.id, **result.to_dict()},
        )
        self._jingle_task = asyncio.create_task(
            self._run_jingle(jingle, pcm, stop), name="bell-jingle")
        return {**self.jingle_info(jingle), **result.to_dict(), "no_ip": [t.name for t in no_ip]}

    async def _run_jingle(self, jingle: JingleSession, pcm: bytes, stop: asyncio.Event) -> None:
        frames = iter_frames(pcm, jingle.rate // 50 * 2)
        started = asyncio.get_running_loop().time()
        step = jingle.rate // 50
        try:
            await asyncio.sleep(LEAD_DELAY)    # команда audio on идёт впереди пакетов
            for i, frame in enumerate(frames):
                if stop.is_set():
                    break
                await self.streamer.send(jingle.destinations, rtp_packet(i, i * step, jingle.ssrc, frame))
                if i >= BURST_FRAMES - 1:
                    await sleep_until(started + LEAD_DELAY + (i - BURST_FRAMES + 2) * FRAME_MS / 1000.0)
            await asyncio.sleep(TAIL_DELAY)
        except Exception:
            log.exception("Ошибка потока джингла")
        finally:
            await self.commands.audio_off(jingle.targets, jingle.session)
            if self.jingle is jingle:
                self.jingle = None
                self._publish()

    async def stop_jingle(self) -> bool:
        task, stop = self._jingle_task, self._jingle_stop
        if task is None or task.done():
            return False
        stop.set()
        await asyncio.wait_for(asyncio.shield(task), 5)
        return True

    # --- представление для панели -----------------------------------------------

    @staticmethod
    def describe(result) -> str:
        text = ", ".join(t.name for t in result.delivered) or "нет ни одного корпуса в сети"
        if result.offline:
            text += "; офлайн: " + ", ".join(t.name for t in result.offline)
        return text

    def live_info(self, live: LiveSession) -> dict:
        return {
            "kind": "live", "user": live.user.get("name"), "targets": live.names,
            "started_at": dt_to_iso(self.state.now(), self.store.tz),
            "frames": live.frames, "session": live.session,
        }

    def jingle_info(self, jingle: JingleSession) -> dict:
        return {
            "kind": "jingle", "title": jingle.title, "user": jingle.user.get("name"),
            "targets": jingle.names, "started_at": jingle.started_at,
            "duration_ms": jingle.duration_ms, "session": jingle.session,
        }

    def status(self) -> dict:
        return {
            "live": self.live_info(self.live) if self.live else None,
            "jingle": self.jingle_info(self.jingle) if self.jingle else None,
        }
