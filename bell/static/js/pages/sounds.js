// Аудиотека: загрузка, предпрослушивание, обрезка фрагмента, статус кэша на корпусах.
import { del, get, post, put } from "../api.js";
import { app } from "../store.js";
import { confirmDialog, fmtBytes, run, showDialog, toast } from "../ui.js";

const CATEGORIES = { bell: "Звонки", jingle: "Джинглы для вещания", music: "Музыка", alarm: "Тревога" };
const CATEGORY_ICONS = { bell: "notifications", jingle: "campaign", music: "music_note", alarm: "warning" };
const MIN_FRAGMENT_MS = 100;
const MIN_WINDOW_MS = 1500;

const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

export function soundsPage() {
  return {
    categories: CATEGORIES,
    list: [],
    filter: "all",
    playing: null,
    uploading: { open: false, busy: false, title: "", category: "bell", file: null, over: false, error: "" },
    trim: {
      open: false, busy: false, sound: null, title: "", category: "bell", error: "", ready: false,
      duration: 0, start: 0, end: 0, viewStart: 0, viewEnd: 0,
    },
    playhead: 0,
    previewing: false,
    _audio: null,
    _ctx: null,
    _buffer: null,
    _source: null,
    _drag: null,
    _raf: 0,
    _loop: 0,
    _onResize: null,

    async init() {
      this._audio = new Audio();
      this._audio.addEventListener("ended", () => { this.playing = null; });
      this._audio.addEventListener("error", () => { this.playing = null; });
      await this.refresh();
      this.$watch("uploading.open", (open) => showDialog(this.$refs.uploadDialog, open));
      this.$watch("trim.open", (open) => {
        showDialog(this.$refs.trimDialog, open);
        if (!open) this.stopPreview();
      });
      this._onResize = () => this.scheduleDraw();
      window.addEventListener("resize", this._onResize);
    },

    destroy() {
      if (this._audio) this._audio.pause();
      this.stopPreview();
      cancelAnimationFrame(this._raf);
      if (this._ctx) this._ctx.close().catch(() => {});
      window.removeEventListener("resize", this._onResize);
    },

    async refresh() {
      this.list = await get("/api/sounds");
      app.sounds = this.list;
    },

    get canEdit() {
      return app.can("sounds.edit");
    },
    get filtered() {
      return this.filter === "all" ? this.list : this.list.filter((sound) => sound.category === this.filter);
    },
    categoryTitle(category) {
      return CATEGORIES[category] || category;
    },
    categoryIcon(category) {
      return CATEGORY_ICONS[category] || "audio_file";
    },
    count(category) {
      return category === "all" ? this.list.length : this.list.filter((sound) => sound.category === category).length;
    },
    seconds(sound) {
      return (sound.duration / 1000).toFixed(1).replace(".", ",") + " с";
    },
    sizeText(sound) {
      return fmtBytes(sound.size);
    },
    bytes(value) {
      return fmtBytes(value);
    },
    clock(ms) {
      return fmtMs(ms);
    },
    lengthText() {
      return ((this.trim.end - this.trim.start) / 1000).toFixed(1).replace(".", ",");
    },
    fragmentText(sound) {
      const cut = sound.trim_start > 0 || (sound.trim_end !== null && sound.trim_end < sound.source_duration);
      return cut
        ? `фрагмент ${fmtMs(sound.trim_start)} — ${fmtMs(sound.trim_end ?? sound.source_duration)} из ${fmtMs(sound.source_duration)}`
        : `целиком · ${fmtMs(sound.source_duration)}`;
    },

    // --- предпрослушивание итогового фрагмента -----------------------------------------
    togglePlay(sound) {
      if (this.playing === sound.id) {
        this._audio.pause();
        this.playing = null;
        return;
      }
      this.stopPreview();
      this._audio.src = sound.urls.audio;
      this._audio.play().then(() => { this.playing = sound.id; }).catch(() => {
        this.playing = null;
        toast("Браузер не смог воспроизвести этот файл", "error");
      });
    },

    // --- загрузка -------------------------------------------------------------------------
    openUpload(file = null) {
      if (!this.canEdit) return;
      this.uploading = {
        open: true, busy: false, error: "", over: false, category: "bell", file: file || null,
        title: file ? file.name.replace(/\.[^.]+$/, "") : "",
      };
    },
    onPick(event) {
      const file = event.target.files && event.target.files[0];
      if (!file) return;
      this.uploading.file = file;
      this.uploading.title = this.uploading.title || file.name.replace(/\.[^.]+$/, "");
      event.target.value = "";
    },
    onDrop(event) {
      this.uploading.over = false;
      const file = event.dataTransfer.files && event.dataTransfer.files[0];
      if (file) {
        this.uploading.file = file;
        this.uploading.title = this.uploading.title || file.name.replace(/\.[^.]+$/, "");
      }
    },
    get maxUploadMb() {
      return (app.meta && app.meta.max_upload_mb) || 50;
    },
    async sendUpload() {
      if (!this.uploading.file) {
        this.uploading.error = "Выберите аудиофайл";
        return;
      }
      const body = new FormData();
      body.append("file", this.uploading.file);
      body.append("title", this.uploading.title.trim() || this.uploading.file.name.replace(/\.[^.]+$/, ""));
      body.append("category", this.uploading.category);
      this.uploading.busy = true;
      this.uploading.error = "";
      await run(async () => {
        const sound = await post("/api/sounds", body);
        toast(`Звук «${sound.title}» добавлен в аудиотеку`, "ok");
        this.uploading.open = false;
        await this.refresh();
      });
      this.uploading.busy = false;
    },

    // --- удаление -------------------------------------------------------------------------
    async remove(sound) {
      const agreed = await confirmDialog({
        title: `Удалить звук «${sound.title}»?`,
        message: "Файл будет удалён с сервера. Действие нельзя отменить.", ok: "Удалить", danger: true,
      });
      if (!agreed) return;
      await run(async () => {
        try {
          await del(`/api/sounds/${sound.id}`);
        } catch (error) {
          if (error.code !== "in_use" && error.code !== "system_sound") throw error;
          const forced = await confirmDialog({
            title: "Звук используется",
            message: error.code === "system_sound"
              ? "Это один из встроенных звуков. События, которые ссылаются на него, получат звонок по умолчанию."
              : "С ним связаны события шаблонов или сигнал тревоги. После удаления они получат звонок по умолчанию.",
            ok: "Всё равно удалить", danger: true,
          });
          if (!forced) return;
          await del(`/api/sounds/${sound.id}?force=true`);
        }
        toast(`Звук «${sound.title}» удалён`, "ok");
        await this.refresh();
      });
    },

    // --- обрезка ----------------------------------------------------------------------------
    openTrim(sound) {
      if (!this.canEdit) return;
      const end = sound.trim_end === null || sound.trim_end === undefined ? sound.source_duration : sound.trim_end;
      this.trim = {
        open: true, busy: false, sound, title: sound.title, category: sound.category, error: "", ready: false,
        duration: sound.source_duration, start: sound.trim_start, end,
        viewStart: 0, viewEnd: sound.source_duration,
      };
      this.playhead = 0;
      this.loadWave(sound);
    },

    async loadWave(sound) {
      this._buffer = null;
      try {
        const response = await fetch(sound.urls.source, { credentials: "same-origin" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const raw = await response.arrayBuffer();
        this._ctx = this._ctx || new (window.AudioContext || window.webkitAudioContext)();
        const buffer = await new Promise((resolve, reject) => {
            // Safari требует колбэк-форму decodeAudioData
            const result = this._ctx.decodeAudioData(raw, resolve, reject);
            if (result && result.then) result.then(resolve, reject);
        });
        if (!this.trim.open || this.trim.sound.id !== sound.id) return;
        this._buffer = buffer;
        this.trim.ready = true;
        this.$nextTick(() => this.drawWave());
      } catch (error) {
        this.trim.error = "Не удалось прочитать файл для обрезки. " + error.message;
      }
    },

    pct(ms) {
      const { viewStart, viewEnd } = this.trim;
      return clamp((ms - viewStart) / (viewEnd - viewStart) * 100, 0, 100);
    },
    timeAt(event) {
      const rect = this.$refs.wave.getBoundingClientRect();
      const x = clamp(event.clientX - rect.left, 0, rect.width);
      return this.trim.viewStart + (x / rect.width) * (this.trim.viewEnd - this.trim.viewStart);
    },
    near(event, ms) {
      const rect = this.$refs.wave.getBoundingClientRect();
      return Math.abs(event.clientX - rect.left - this.pct(ms) / 100 * rect.width) < 14;
    },
    waveDown(event) {
      if (!this.trim.ready || !this.canEdit || event.button !== 0) return;
      event.currentTarget.setPointerCapture(event.pointerId);
      const time = this.timeAt(event);
      this.stopPreview();
      if (this.near(event, this.trim.start)) this._drag = "start";
      else if (this.near(event, this.trim.end)) this._drag = "end";
      else {
        this._drag = "new";
        this._anchor = time;
        this.trim.start = this.trim.end = clamp(time, 0, this.trim.duration);
      }
      this.waveMove(event);
    },
    waveMove(event) {
      if (!this._drag) return;
      const time = clamp(this.timeAt(event), 0, this.trim.duration);
      if (this._drag === "start") this.trim.start = Math.round(clamp(time, 0, this.trim.end - MIN_FRAGMENT_MS));
      else if (this._drag === "end") this.trim.end = Math.round(clamp(time, this.trim.start + MIN_FRAGMENT_MS, this.trim.duration));
      else {
        this.trim.start = Math.round(Math.min(this._anchor, time));
        this.trim.end = Math.round(Math.max(this._anchor, time));
      }
      this.scheduleDraw();
    },
    waveUp() {
      this._drag = null;
    },
    setStart(value) {
      const ms = clamp(Math.round(Number(value) * 1000) || 0, 0, this.trim.end - MIN_FRAGMENT_MS);
      this.trim.start = ms;
      this.scheduleDraw();
    },
    setEnd(value) {
      const ms = clamp(Math.round(Number(value) * 1000) || this.trim.duration, this.trim.start + MIN_FRAGMENT_MS, this.trim.duration);
      this.trim.end = ms;
      this.scheduleDraw();
    },
    zoom(factor) {
      const { viewStart, viewEnd, start, end } = this.trim;
      if (factor < 1 && viewEnd - viewStart >= this.trim.duration) return;
      const center = (start + end) / 2;
      let span = clamp((viewEnd - viewStart) * factor, MIN_WINDOW_MS, this.trim.duration);
      const view = clamp(center - span / 2, 0, this.trim.duration - span);
      this.trim.viewStart = view;
      this.trim.viewEnd = view + span;
      this.scheduleDraw();
    },

    scheduleDraw() {
      if (this._raf) return;
      this._raf = requestAnimationFrame(() => {
        this._raf = 0;
        this.drawWave();
      });
    },

    drawWave() {
      const canvas = this.$refs.waveCanvas;
      const buffer = this._buffer;
      if (!canvas || !buffer || !this.trim.open) return;
      const ratio = window.devicePixelRatio || 1;
      const width = canvas.clientWidth;
      const height = canvas.clientHeight;
      if (!width || !height) return;
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
      const ctx = canvas.getContext("2d");
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      ctx.clearRect(0, 0, width, height);

      const data = buffer.getChannelData(0);
      const total = data.length;
      const { viewStart, viewEnd, start, end } = this.trim;
      const first = clamp(Math.floor(viewStart / 1000 * buffer.sampleRate), 0, total);
      const last = clamp(Math.ceil(viewEnd / 1000 * buffer.sampleRate), 0, total);
      const columns = Math.max(1, Math.floor(width));
      const block = Math.max(1, Math.floor((last - first) / columns));
      const step = Math.max(1, block >> 4);
      const middle = height / 2;
      const styles = getComputedStyle(document.documentElement);
      const plain = styles.getPropertyValue("--outline").trim() || "#888";
      const accent = styles.getPropertyValue("--primary").trim() || "#0061a4";
      for (let column = 0; column < columns; column++) {
        let peak = 0;
        const base = first + column * block;
        for (let index = base; index < base + block && index < total; index += step) {
          const value = Math.abs(data[index]);
          if (value > peak) peak = value;
        }
        const moment = viewStart + (column / columns) * (viewEnd - viewStart);
        ctx.fillStyle = moment >= start && moment <= end ? accent : plain;
        const half = Math.max(0.75, peak * middle * 0.94);
        ctx.fillRect(column, middle - half, 1, half * 2);
      }
    },

    // --- просмотр выделенного фрагмента -----------------------------------------------------
    async togglePreview() {
      if (this.previewing) return this.stopPreview();
      const buffer = this._buffer;
      if (!buffer) return;
      try {
        this._ctx = this._ctx || new (window.AudioContext || window.webkitAudioContext)();
        if (this._ctx.state === "suspended") await this._ctx.resume();
      } catch (error) {
        return toast("Браузер не разрешил воспроизведение", "error");
      }
      const source = this._ctx.createBufferSource();
      source.buffer = buffer;
      source.connect(this._ctx.destination);
      const from = this.trim.start / 1000;
      const length = Math.max(0.05, (this.trim.end - this.trim.start) / 1000);
      source.start(0, from, length);
      source.addEventListener("ended", () => { if (this._source === source) this.stopPreview(); });
      this._source = source;
      this.previewing = true;
      const begun = this._ctx.currentTime;
      const loop = () => {
        if (this._source !== source) return;
        this.playhead = clamp(this.trim.start + (this._ctx.currentTime - begun) * 1000, this.trim.start, this.trim.end);
        this._loop = requestAnimationFrame(loop);
      };
      loop();
    },
    stopPreview() {
      cancelAnimationFrame(this._loop);
      if (this._source) {
        try { this._source.stop(); } catch (error) { /* уже остановлен */ }
        this._source.disconnect();
        this._source = null;
      }
      this.previewing = false;
    },

    async saveTrim() {
      const trim = this.trim;
      if (!trim.title.trim()) {
        trim.error = "Укажите название звука";
        return;
      }
      trim.busy = true;
      trim.error = "";
      const whole = trim.end >= trim.duration - 20;
      await run(async () => {
        await put(`/api/sounds/${trim.sound.id}`, {
          title: trim.title.trim(),
          category: trim.category,
          trim_start_ms: trim.start,
          trim_end_ms: whole ? null : trim.end,
        });
        toast("Звук сохранён. Контроллеры получат новый фрагмент при следующей синхронизации.", "ok");
        trim.open = false;
        await this.refresh();
      });
      trim.busy = false;
    },
  };
}

/** 65300 → «1:05.3». */
function fmtMs(ms) {
  const tenths = Math.round((ms || 0) / 100);
  const minutes = Math.floor(tenths / 600);
  const seconds = Math.floor((tenths % 600) / 10);
  return `${minutes}:${String(seconds).padStart(2, "0")}.${tenths % 10}`;
}
