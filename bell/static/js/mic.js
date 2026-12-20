// Микрофон браузера → PCM 16 бит моно с частотой сервера, кадры по 20 мс → WebSocket → сервер → RTP → контроллеры.
//
// Для захвата микрофона браузеру нужен защищённый контекст (HTTPS или localhost) — см. deploy/.
import Alpine from "../vendor/alpine.min.js";

const CLOSE_REASONS = {
  4401: "Сессия истекла — войдите снова.",
  4403: "Нет права на голосовое вещание.",
  1008: "Запрос отправлен с чужого сайта.",
  1011: "Ошибка на сервере во время вещания.",
};

export class Microphone {
  constructor() {
    this.meter = Alpine.reactive({ level: 0 });
    this.opened = false;
    this.sending = false;
    this.error = null;
    this.ctx = null;
    this._tail = new Float32Array(0);
    this._pos = 0;
    this._ratio = 1;
    this._data = new Float32Array(256);
    this._out = new Float32Array(512);
  }

  /** Просит разрешение и собирает граф обработки. Вызывать из действия пользователя. */
  async open() {
    this.error = null;
    if (this.opened) {
      if (this.ctx.state === "suspended") await this.ctx.resume();
      return true;
    }
    if (!window.isSecureContext) {
      this.error = "Микрофон доступен только по HTTPS. Откройте панель по защищённому адресу — см. документацию по установке.";
      return false;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.AudioWorkletNode || !window.AudioContext) {
      this.error = "Браузер не поддерживает захват микрофона. Нужен актуальный Chrome, Edge, Firefox или Safari.";
      return false;
    }
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      });
    } catch (error) {
      this.error = {
        NotAllowedError: "Доступ к микрофону запрещён. Разрешите его в настройках браузера (значок замка в адресной строке).",
        NotFoundError: "Микрофон не найден. Подключите его и попробуйте снова.",
        NotReadableError: "Микрофон занят другим приложением.",
      }[error.name] || `Не удалось открыть микрофон (${error.name}).`;
      return false;
    }
    try {
      this.ctx = new AudioContext({ latencyHint: "interactive" });
      await this.ctx.resume();
      await this.ctx.audioWorklet.addModule("/static/js/worklet.js");
      const source = this.ctx.createMediaStreamSource(this.stream);
      this.analyser = this.ctx.createAnalyser();
      this.analyser.fftSize = 1024;
      this._probe = new Float32Array(this.analyser.fftSize);
      const tap = new AudioWorkletNode(this.ctx, "pcm-tap");
      const mute = this.ctx.createGain();
      mute.gain.value = 0;
      source.connect(this.analyser);
      source.connect(tap);
      tap.connect(mute);
      mute.connect(this.ctx.destination);        // без выхода граф не «прокачивается» движком
      tap.port.onmessage = (event) => this._consume(event.data);
      this.opened = true;
      this._meterLoop();
    } catch (error) {
      this.close();
      this.error = `Не удалось запустить обработку звука (${error.name || error}).`;
      return false;
    }
    return true;
  }

  /** Параметры, присланные сервером в сообщении ready. */
  setFormat(rate, frameBytes, onFrame) {
    this._ratio = this.ctx ? this.ctx.sampleRate / rate : 1;
    const samples = Math.floor(frameBytes / 2);
    this._frame = new Float32Array(samples);
    this._int16 = new Int16Array(samples);
    this._onFrame = onFrame;
    this.stopSending();
  }

  startSending() {
    this._tail = new Float32Array(0);
    this._pos = 0;
    this._fill = 0;
    this.sending = true;
  }

  stopSending() {
    this.sending = false;
    this._fill = 0;
  }

  close() {
    this.sending = false;
    if (this.stream) this.stream.getTracks().forEach((track) => track.stop());
    this.stream = null;
    if (this.ctx) this.ctx.close().catch(() => {});
    this.ctx = null;
    this.opened = false;
    this.meter.level = 0;
  }

  _consume(chunk) {
    if (!this.sending || !this._frame) return;
    let source = chunk;
    let length = chunk.length;
    if (this._ratio !== 1) {
      length = this._resample(chunk);
      source = this._out;
    }
    const frame = this._frame;
    let offset = 0;
    while (length - offset >= frame.length - this._fill) {
      const take = frame.length - this._fill;
      frame.set(source.subarray(offset, offset + take), this._fill);
      offset += take;
      this._fill = 0;
      this._emit();
    }
    const rest = length - offset;
    if (rest > 0) {
      frame.set(source.subarray(offset), this._fill);
      this._fill = rest;
    }
  }

  /** Линейная передискретизация; несъеденный хвост переносится в следующий кадр без шва. */
  _resample(chunk) {
    const tail = this._tail;
    const total = tail.length + chunk.length;
    if (this._data.length < total) this._data = new Float32Array(total + 64);
    const data = this._data;
    data.set(tail, 0);
    data.set(chunk, tail.length);
    const out = this._out;
    const ratio = this._ratio;
    let pos = this._pos;
    let count = 0;
    while (pos + 1 < total) {
      const index = Math.floor(pos);
      const frac = pos - index;
      out[count++] = data[index] + (data[index + 1] - data[index]) * frac;
      pos += ratio;
    }
    const keep = Math.floor(pos);
    this._tail = data.slice(keep, total);
    this._pos = pos - keep;
    return count;
  }

  _emit() {
    if (!this._onFrame) return;
    const frame = this._frame;
    const int16 = this._int16;
    for (let i = 0; i < frame.length; i++) {
      const sample = frame[i] > 1 ? 1 : frame[i] < -1 ? -1 : frame[i];
      int16[i] = sample < 0 ? sample * 32768 : sample * 32767;
    }
    this._onFrame(int16.buffer.slice(0));       // копия: буфер будет заполнен заново
  }

  _meterLoop() {
    const loop = () => {
      if (!this.opened) return;
      this.analyser.getFloatTimeDomainData(this._probe);
      let sum = 0;
      const probe = this._probe;
      for (let i = 0; i < probe.length; i++) sum += probe[i] * probe[i];
      const db = 20 * Math.log10(Math.sqrt(sum / probe.length) + 1e-9);
      const target = Math.max(0, Math.min(1, (db + 58) / 58));
      this.meter.level += (target - this.meter.level) * (target > this.meter.level ? 0.55 : 0.12);
      requestAnimationFrame(loop);
    };
    requestAnimationFrame(loop);
  }
}

/** WebSocket сеанса вещания. handlers: onReady, onStage, onError(message), onClose(reason|null, event). */
export class VoiceLink {
  constructor(mic, handlers) {
    this.mic = mic;
    this.handlers = handlers;
    this.ws = null;
    this.session = null;
  }

  get active() {
    return this.ws !== null;
  }

  open({ targets = [], chime = null } = {}) {
    this.stop();
    const params = new URLSearchParams();
    if (targets.length) params.set("targets", targets.join(","));
    if (chime) params.set("chime", String(chime));
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${scheme}://${location.host}/api/broadcast/ws?${params}`);
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    this.session = null;
    ws.onmessage = (event) => {
      const message = JSON.parse(event.data);
      if (message.type === "ready") {
        this.session = message;
        this.mic.setFormat(message.rate, message.frame_bytes, (frame) => {
          if (ws.readyState === WebSocket.OPEN) ws.send(frame);
        });
        if (this.handlers.onReady) this.handlers.onReady(message);
      } else if (message.type === "stage") {
        if (message.stage === "live") this.mic.startSending();
        if (this.handlers.onStage) this.handlers.onStage(message);
      } else if (message.type === "error") {
        this._fail(message.message || "Сервер прервал вещание");
      }
    };
    ws.onclose = (event) => {
      if (this.ws !== ws) return;                 // закрыли сами через stop()
      this.ws = null;
      this.mic.stopSending();
      if (this.handlers.onClose) this.handlers.onClose(CLOSE_REASONS[event.code] || null, event);
    };
    ws.onerror = () => {
      /* причина будет в onclose */
    };
  }

  _fail(message) {
    const ws = this.ws;
    this.ws = null;
    this.mic.stopSending();
    if (ws && ws.readyState === WebSocket.OPEN) ws.close(4000);
    if (this.handlers.onClose) this.handlers.onClose(message, null);
  }

  stop() {
    const ws = this.ws;
    this.ws = null;
    this.session = null;
    this.mic.stopSending();
    // уже отправленные кадры серверу ещё нужно доправить (хвост ≈ 0,35 с) — сессию он закроет сам
    if (ws && ws.readyState <= WebSocket.OPEN) ws.close(1000, "done");
  }
}
