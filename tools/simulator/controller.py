#!/usr/bin/env python3
"""Симулятор контроллера корпуса — программная реализация docs/PROTOCOL.md.

Повторяет поведение прошивки (§5–§9): подключается к брокеру с Last Will, следит
за сердцебиением сервера, скачивает пакет расписания, подаёт звонки по локальному
плану в автономии, принимает RTP-поток. Нужен, чтобы проверить сервер без железа
и показать панель в действии.

    python tools/simulator/controller.py --node k1 --token XXXX \\
        --server http://127.0.0.1:8000 --mqtt 127.0.0.1:1883 --ip 127.0.0.1
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import signal
import struct
import time
import wave
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import aiomqtt
import httpx

HEARTBEAT_DEAD = 30.0         # с без сердцебиения → автономный режим
SERVER_GRACE = 1.5            # с ждём команду сервера, потом звоним сами
FIRMWARE = "sim-1.0"
RTP_HEADER = struct.Struct("!BBHII")


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class AudioSession:
    session: str
    ssrc: int
    rate: int
    started: float = field(default_factory=time.monotonic)
    packets: int = 0
    bytes: int = 0
    last_arrival: float = 0.0
    max_gap_ms: float = 0.0
    first_seq: int | None = None
    lost: int = 0


class RtpProtocol(asyncio.DatagramProtocol):
    def __init__(self, controller: "Controller") -> None:
        self.controller = controller

    def datagram_received(self, data: bytes, addr) -> None:
        self.controller.on_rtp(data)


class Controller:
    def __init__(self, **opts: Any) -> None:
        self.node = opts["node"]
        self.token = opts["token"]
        self.server = opts["server"].rstrip("/")
        self.mqtt_host = opts["mqtt_host"]
        self.mqtt_port = opts["mqtt_port"]
        self.mqtt_user = opts.get("mqtt_user")
        self.mqtt_pass = opts.get("mqtt_pass")
        self.base = opts.get("base") or "schoolbell"
        self.ip = opts["ip"]
        self.udp_port = opts["port"]
        self.wav_path = opts.get("wav")
        self.quiet = opts.get("quiet", False)
        self.boot = opts.get("boot", 1)
        self.http_transport = opts.get("http_transport")     # ASGI-транспорт для запуска в одном процессе

        self.bundle: dict | None = None
        self.cache: dict[int, str] = {}
        self.config: dict = {}
        self.volume = 80
        self.relay = False
        self.playing = "idle"
        self.alarm = False
        self.offline = False
        self.last_heartbeat: float | None = None
        self.mqtt_up = False
        self.bundle_version = 0
        self.outbox: list[dict] = []
        self.rung: set[str] = set()
        self.day_key = ""
        self.session: AudioSession | None = None
        self.sessions: list[dict] = []                      # статистика завершённых сессий звука
        self.transport = None
        self._wav = None
        self._wav_rate = 0
        self._stop = asyncio.Event()
        self.started = time.monotonic()
        self._offset = int(opts.get("clock_offset_ms", 0))

    # --- вывод -------------------------------------------------------------------

    def say(self, text: str, kind: str = "·") -> None:
        if not self.quiet:
            stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            print(f"[{stamp}] {self.node:<6} {kind} {text}", flush=True)

    def log_event(self, ev: str, msg: str, ok: bool = True, **data) -> None:
        self.outbox.append({"ts": now_ms() + self._offset, "ev": ev, "msg": msg, "ok": ok, "data": data or None})
        self.say(f"{ev}: {msg}", "✎")

    def local_now(self) -> datetime:
        offset = self.bundle["tz_offset_min"] if self.bundle else 0
        return datetime.now(timezone.utc) + timedelta(minutes=offset) + timedelta(milliseconds=self._offset)

    # --- запуск ------------------------------------------------------------------

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: RtpProtocol(self), local_addr=(self.ip, self.udp_port))
        self.say(f"запуск: MQTT {self.mqtt_host}:{self.mqtt_port}, сервер {self.server}, "
                 f"RTP {self.ip}:{self.udp_port}", "■")
        self.log_event("boot", f"Симулятор запущен, boot={self.boot}")
        asyncio.create_task(self._status_loop(), name="status")
        asyncio.create_task(self._local_scheduler(), name="scheduler")
        asyncio.create_task(self._log_flusher(), name="logs")
        try:
            while not self._stop.is_set():
                try:
                    await self._mqtt_session()
                except (aiomqtt.MqttError, OSError) as exc:
                    self.mqtt_up = False
                    self.say(f"брокер недоступен ({exc}) — повтор через 2 с", "!")
                    await asyncio.sleep(2)
        finally:
            # WAV пишется одной дорожкой через все сессии; заголовок оформляется при закрытии
            if self._wav is not None:
                self._wav.close()
            self.transport.close()

    async def _mqtt_session(self) -> None:
        will = aiomqtt.Will(self.topic(f"node/{self.node}/status"), '{"online": false}', qos=1, retain=True)
        async with aiomqtt.Client(
                hostname=self.mqtt_host, port=self.mqtt_port, username=self.mqtt_user,
                password=self.mqtt_pass, identifier=f"sim-{self.node}", keepalive=30, will=will) as client:
            self.client = client
            for suffix in ("heartbeat", f"cmd/{self.node}/#"):
                await client.subscribe(self.topic(suffix), qos=1)
            self.mqtt_up = True
            await self.publish_status()
            # приём сообщений и флаг остановки ждём наперегонки: иначе спокойный брокер
            # (нет ни одного сообщения) не даст процессу завершиться по SIGTERM
            pump = asyncio.create_task(self._pump(client))
            stopper = asyncio.create_task(self._stop.wait())
            try:
                await asyncio.wait({pump, stopper}, return_when=asyncio.FIRST_COMPLETED)
                if pump.done() and not pump.cancelled():
                    pump.result()                        # ошибка соединения — наружу, к переподключению
            finally:
                for task in (pump, stopper):
                    task.cancel()
                self.mqtt_up = False
                self.client = None

    async def _pump(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            await self._handle(message.topic.value, message.payload)

    def topic(self, suffix: str) -> str:
        return f"{self.base}/{suffix}"

    async def publish(self, suffix: str, payload: Any, retain: bool = False) -> None:
        raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        await self.client.publish(self.topic(suffix), raw, qos=1, retain=retain)

    # --- телеметрия ---------------------------------------------------------------

    def status(self) -> dict:
        return {
            "online": True, "node": self.node, "fw": FIRMWARE, "boot": self.boot, "ip": self.ip,
            "uptime": int(time.monotonic()), "heap": 210000 + (self.boot * 997) % 5000, "temp": 41.5,
            "link": True, "rtc": True, "rtc_offset_ms": -12, "time_synced": True, "relay": self.relay,
            "playing": self.playing, "bundle": self.bundle_version, "volume": self.volume,
            "cache_ids": sorted(self.cache), "cache_free": 3_000_000, "offline": self.offline,
        }

    async def publish_status(self) -> None:
        if self.mqtt_up:
            await self.publish(f"node/{self.node}/status", self.status(), retain=True)

    async def _status_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(10)
            try:
                await self.publish_status()
            except (aiomqtt.MqttError, AttributeError):
                pass

    async def _log_flusher(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(2)
            if self.outbox and self.mqtt_up:
                batch, self.outbox = self.outbox[:50], self.outbox[50:]
                try:
                    await self.publish(f"node/{self.node}/log", {"events": batch})
                except aiomqtt.MqttError:
                    self.outbox = batch + self.outbox

    # --- обработка команд ---------------------------------------------------------

    async def _handle(self, topic: str, payload: bytes) -> None:
        try:
            data = json.loads(payload or b"{}")
        except ValueError:
            return
        if topic.endswith("/heartbeat"):
            await self._heartbeat(data)
            return
        command = topic.rsplit("/", 1)[-1]
        handler = getattr(self, f"cmd_{command}", None)
        if handler is None:
            self.say(f"неизвестная команда {command}: {data}", "?")
            return
        await handler(data)

    async def ack(self, data: dict, ok: bool = True, **extra: Any) -> None:
        await self.publish(f"node/{self.node}/ack", {"cmd_id": data.get("cmd_id"), "type": data.get("type"),
                                                     "ok": ok, **extra})

    async def _heartbeat(self, data: dict) -> None:
        if data.get("online") is False:
            # Last Will сервера: он остановился — сразу в автономный режим, не ждём 30 с
            self.last_heartbeat = None
            if not self.offline:
                self.offline = True
                self.log_event("offline.enter", "Сервер остановлен (Last Will) — автономный режим")
                await self.publish_status()
            return
        self.last_heartbeat = time.monotonic()
        if self.offline:
            self.offline = False
            self.log_event("offline.exit", "Связь с сервером восстановлена")
        version = int(data.get("version") or 0)
        if version != self.bundle_version:
            await self.cmd_sync({"version": version})

    async def cmd_sync(self, data: dict) -> None:
        version = int(data.get("version") or 0)
        if version == self.bundle_version and not data.get("force"):
            return
        async with httpx.AsyncClient(base_url=self.server, timeout=10, transport=self.http_transport,
                                     headers={"Authorization": f"Bearer {self.token}"}) as http:
            response = await http.get("/api/controller/bundle")
            if response.status_code != 200:
                self.log_event("bundle.fail", f"HTTP {response.status_code} при загрузке пакета", False)
                return
            bundle = response.json()
            for sound in bundle["sounds"]:
                if self.cache.get(sound["id"]) == sound["sha256"]:
                    continue
                sound_file = await http.get(f"/api/controller/files/{sound['file']}")
                if sound_file.status_code == 200 and hashlib.sha256(sound_file.content).hexdigest() == sound["sha256"]:
                    self.cache[sound["id"]] = sound["sha256"]
                    self.log_event("sound.download", f"Звук #{sound['id']} сохранён во flash ({len(sound_file.content)} Б)")
                else:
                    self.log_event("sound.download", f"Звук #{sound['id']} не скачался", False)
        self.cache = {sid: sha for sid, sha in self.cache.items()
                      if sid in {s["id"] for s in bundle["sounds"]}}
        self.bundle, self.bundle_version = bundle, int(bundle["version"])
        self.day_key = ""
        self.log_event("bundle.update", f"Пакет расписания v{self.bundle_version} применён: "
                                        f"{len(bundle['templates'])} шаблонов, {len(bundle['sounds'])} звуков")
        await self.publish_status()

    async def cmd_config(self, data: dict) -> None:
        self.config = data
        self.volume = int(data.get("volume", self.volume))
        await self.publish_status()

    async def cmd_play(self, data: dict) -> None:
        ref = data.get("ref")
        if ref:
            key = f"{ref['date']}:{ref['t']}"
            if key in self.rung:
                return
            self.rung.add(key)
        received = now_ms() + self._offset
        at = int(data.get("at") or received)
        delta = at - received
        source = "расписание" if data.get("source") == "schedule" else "вручную"
        cached = data.get("sound_id") in self.cache
        sound = f"звук #{data.get('sound_id')}" if cached else "встроенный звонок"
        self.log_event("bell.play", f"«{data.get('label') or 'звонок'}» ({source}), {sound}"
                                     + (", реле" if data.get("relay") else ""))
        # как в прошивке: часам можно верить → старт точно в at, иначе сразу
        started = at if -250 <= delta <= 1000 else received
        await self.ack(data, delta_ms=delta, start_ms=started)
        # звук «играет» в отдельной задаче — обработка команд не ждёт его окончания
        asyncio.create_task(self._play(data.get("label") or "звонок", relay=bool(data.get("relay")),
                                       relay_ms=int(data.get("relay_ms") or 800)))

    async def _play(self, label: str, relay: bool, relay_ms: int, bell: bool = True, duration: float = 2.0) -> None:
        if relay:
            self.relay = True
            asyncio.get_running_loop().call_later(min(relay_ms, 30000) / 1000.0, self._relay_off)
        self.playing = "bell" if bell else "jingle"
        self.say(f"▶ ЗВОНОК «{label}»", "▶")
        await asyncio.sleep(duration)
        if self.playing in ("bell", "jingle"):
            self.playing = "idle"
        await self.publish_status()

    def _relay_off(self) -> None:
        self.relay = False

    async def cmd_stop(self, data: dict) -> None:
        self.playing = "idle"
        await self.ack(data)

    async def cmd_alarm(self, data: dict) -> None:
        active = data.get("state") == "on"
        self.alarm = active
        self.playing = "alarm" if active else "idle"
        self.log_event("alarm.on" if active else "alarm.off",
                       "Сигнал тревоги запущен" if active else "Сигнал тревоги снят")
        self.say("▲ ТРЕВОГА" if active else "тревога снята", "▲" if active else "·")
        await self.ack(data)
        await self.publish_status()

    async def cmd_relay(self, data: dict) -> None:
        state = data.get("state")
        ms = int(data.get("ms") or 800)
        self.relay = state != "off"
        if state == "pulse":
            asyncio.get_running_loop().call_later(ms / 1000.0, self._relay_off)
        self.say(f"реле: {state}" + (f" {ms} мс" if state == "pulse" else ""))
        await self.ack(data)
        await self.publish_status()

    async def cmd_audio(self, data: dict) -> None:
        if data.get("state") == "off":
            await self._end_session()
            await self.ack(data)
            return
        await self._end_session()
        self.session = AudioSession(data["session"], int(data["ssrc"]), int(data.get("rate") or 22050))
        if self.wav_path and (self._wav is None or self._wav_rate != self.session.rate):
            # все сессии одной частоты пишутся в один файл подряд
            self._wav = wave.open(self.wav_path, "wb")
            self._wav.setnchannels(1)
            self._wav.setsampwidth(2)
            self._wav.setframerate(self.session.rate)
            self._wav_rate = self.session.rate
        self.playing = "live"
        self.say(f"сессия звука {data['session']} (rate={self.session.rate})", "♪")
        await self.ack(data)

    async def cmd_restart(self, data: dict) -> None:
        await self.ack(data)
        self.say("перезагрузка (симуляция)")
        self._stop.set()

    # --- RTP ----------------------------------------------------------------------

    def on_rtp(self, data: bytes) -> None:
        session = self.session
        if session is None or len(data) < RTP_HEADER.size:
            return
        _version, _pt, seq, _ts, ssrc = RTP_HEADER.unpack_from(data)
        if ssrc != session.ssrc:
            return
        arrival = time.monotonic()
        if session.packets:
            session.max_gap_ms = max(session.max_gap_ms, (arrival - session.last_arrival) * 1000)
            expected = (session.first_seq + session.packets) & 0xFFFF
            if seq != expected:
                session.lost += ((seq - expected) & 0xFFFF) or 0
        else:
            session.first_seq = seq
        session.last_arrival = arrival
        session.packets += 1
        session.bytes += len(data) - RTP_HEADER.size
        if self._wav is not None:
            self._wav.writeframes(data[RTP_HEADER.size:])

    async def _end_session(self) -> None:
        session, self.session = self.session, None
        if session is None:
            return
        seconds = session.bytes / 2 / session.rate
        self.sessions.append({"session": session.session, "packets": session.packets, "seconds": seconds,
                              "lost": session.lost, "max_gap_ms": session.max_gap_ms, "rate": session.rate})
        self.say(f"сессия {session.session}: {session.packets} пакетов, {seconds:.2f} с звука, "
                 f"потеряно {session.lost}, макс. интервал {session.max_gap_ms:.0f} мс", "■")
        if self.playing == "live":
            self.playing = "idle"
        self.log_event("audio.off", f"Принято {seconds:.1f} с звука, потерь {session.lost}")

    # --- локальный планировщик ----------------------------------------------------

    async def _local_scheduler(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(0.25)
            if self.bundle is None or self.alarm:
                continue
            alive = self.mqtt_up and (
                time.monotonic() - self.started < 5 if self.last_heartbeat is None
                else time.monotonic() - self.last_heartbeat <= HEARTBEAT_DEAD)
            if not alive and not self.offline:
                self.offline = True
                self.log_event("offline.enter", "Нет сердцебиения сервера — автономный режим")
                await self.publish_status()
            elif alive and self.offline:
                self.offline = False          # сердцебиение вернулось без явного события
            now = self.local_now()
            day = now.date().isoformat()
            if day != self.day_key:
                self.day_key, self.rung = day, set()
            key = day
            template_id = self.bundle["days"].get(key, "auto")
            if template_id == "auto":
                template_id = self.bundle["weekday"].get(str(now.weekday()))
            if template_id is None:
                continue
            template = next((t for t in self.bundle["templates"] if t["id"] == template_id), None)
            if template is None:
                continue
            midnight = datetime.combine(now.date(), datetime.min.time(), tzinfo=now.tzinfo)
            for event in template["events"]:
                when = midnight + timedelta(seconds=event["t"])
                ref = f"{key}:{event['t']}"
                if ref in self.rung or when > now:
                    continue
                # сервер жив → даём ему время отправить команду
                if not self.offline and now < when + timedelta(seconds=SERVER_GRACE):
                    continue
                self.rung.add(ref)
                reason = "автономно" if self.offline else "нет команды сервера"
                self.log_event("bell.play", f"«{event.get('label') or event['kind']}» ({reason})")
                await self._play(event.get("label") or event["kind"], bool(event.get("relay")), 800)
                break


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Симулятор контроллера корпуса (см. docs/PROTOCOL.md)")
    parser.add_argument("--node", required=True, help="идентификатор корпуса, например k1")
    parser.add_argument("--token", required=True, help="токен корпуса из панели")
    parser.add_argument("--server", required=True, help="URL сервера, http://10.1.1.5:8000")
    parser.add_argument("--mqtt", required=True, help="брокер, 10.1.1.5:1883")
    parser.add_argument("--mqtt-user", default=None)
    parser.add_argument("--mqtt-pass", default=None)
    parser.add_argument("--base", default="schoolbell", help="базовый топик")
    parser.add_argument("--ip", default="127.0.0.1", help="адрес для приёма RTP (unicast)")
    parser.add_argument("--port", type=int, default=5004, help="UDP-порт RTP")
    parser.add_argument("--wav", default=None, help="записать принятый звук в WAV")
    parser.add_argument("--clock-offset-ms", type=int, default=0, help="сдвиг часов контроллера")
    parser.add_argument("--boot", type=int, default=1)
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


async def amain(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    host, _, port = args.mqtt.partition(":")
    controller = Controller(
        node=args.node, token=args.token, server=args.server, mqtt_host=host, mqtt_port=int(port or 1883),
        mqtt_user=args.mqtt_user, mqtt_pass=args.mqtt_pass, base=args.base, ip=args.ip, port=args.port,
        wav=args.wav, quiet=args.quiet, boot=args.boot, clock_offset_ms=args.clock_offset_ms)
    controller.wav_path = args.wav
    def stop(*_args) -> None:
        controller._stop.set()

    for signal_number in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, ValueError):
            asyncio.get_running_loop().add_signal_handler(signal_number, stop)
    try:
        await controller.run()
    except KeyboardInterrupt:
        pass
    finally:
        for signal_number in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                asyncio.get_running_loop().remove_signal_handler(signal_number)


if __name__ == "__main__":
    asyncio.run(amain())
