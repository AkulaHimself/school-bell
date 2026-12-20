// Голосовое вещание: выбор корпусов, микрофон (удержание / фиксация), уровень сигнала, быстрые джинглы.
import { get, post } from "../api.js";
import { app } from "../store.js";
import { Microphone, VoiceLink } from "../mic.js";
import { run, toast } from "../ui.js";

const CONNECT_TIMEOUT = 10_000;

export function broadcastPage() {
  return {
    zones: [],                 // выбранные корпуса; при all === true — все корпуса
    all: true,
    mode: "hold",              // hold — говорить, пока кнопка удерживается; toggle — нажатие включает и выключает
    chime: 0,                  // 0 — без гонга перед микрофоном
    presets: [],
    state: "idle",             // idle | connecting | chime | live
    micError: "",
    mic: null,
    link: null,
    secure: window.isSecureContext,
    _watchdog: null,

    init() {
      this.mic = new Microphone();
      this.link = new VoiceLink(this.mic, {
        onStage: (message) => {
          clearTimeout(this._watchdog);
          this.state = message.stage === "chime" ? "chime" : "live";
        },
        onClose: (reason) => {
          clearTimeout(this._watchdog);
          this.state = "idle";
          if (reason) toast(reason, "error");
        },
      });
      this._release = () => this.micUp();
      window.addEventListener("blur", this._release);
      get("/api/broadcast/presets").then((list) => { this.presets = list; }).catch(() => {});
    },

    destroy() {
      this.link.stop();
      this.mic.close();
      window.removeEventListener("blur", this._release);
    },

    // --- корпуса (зоны) -----------------------------------------------------------------
    get buildings() {
      return app.buildings.filter((building) => building.enabled);
    },
    get anyOnline() {
      return this.targetList.some((building) => app.isOnline(building.id));
    },
    get targetList() {
      return this.all ? this.buildings : this.buildings.filter((building) => this.zones.includes(building.id));
    },
    get targetIds() {
      return this.all ? [] : this.targetList.map((building) => building.id);
    },
    get targetNames() {
      return this.all ? "все корпуса" : this.targetList.map((building) => building.name).join(", ");
    },
    toggleZone(id) {
      const index = this.zones.indexOf(id);
      if (index >= 0) this.zones.splice(index, 1); else this.zones.push(id);
      this.all = this.zones.length === this.buildings.length;
      if (!this.zones.length) this.all = true;        // пустой список = все корпуса: не оставляем «ничего»
    },
    selectAll() {
      this.all = true;
      this.zones = [];
    },

    // --- микрофон -------------------------------------------------------------------------
    get hasJingle() {
      const now = app.broadcast;
      return !!(now && now.jingle);
    },
    get broadcastTitle() {
      const now = app.broadcast;
      if (!now) return "";
      return now.live ? "Идёт живое вещание" : now.jingle ? "В эфире джингл" : "";
    },
    get broadcastText() {
      const now = app.broadcast;
      if (!now || !now.live && !now.jingle) return "";
      return now.live
        ? `${now.live.user || "Оператор"} говорит: ${(now.live.targets || []).join(", ")}`
        : `«${now.jingle.title}»: ${(now.jingle.targets || []).join(", ")}`;
    },
    get level() {
      return this.mic ? this.mic.meter.level : 0;
    },
    get opened() {
      return this.mic && this.mic.opened;
    },
    get live() {
      return this.state === "live";
    },
    get stateTitle() {
      return { idle: this.opened ? "Микрофон готов" : "Нажмите, чтобы говорить",
        connecting: "Подключение…", chime: "Сначала звучит гонг…", live: "ЭФИР — вас слышат" }[this.state] || "";
    },
    get stateHint() {
      if (!this.secure) return "Для микрофона нужен HTTPS. Джинглы работают и по HTTP.";
      if (this.micError) return this.micError;
      if (this.state === "connecting") return "Сервер открывает сессию в корпусах: " + this.targetNames;
      if (this.state === "chime") return "Говорите после того, как гонг закончится.";
      if (this.state === "live") return (this.mode === "hold" ? "Отпустите кнопку, чтобы закончить." : "Нажмите кнопку ещё раз, чтобы закончить.") + " Корпуса: " + this.targetNames;
      return this.mode === "hold" ? "Удерживайте кнопку (или пробел) — говорите в микрофон." : "Нажмите кнопку — микрофон включится до следующего нажатия.";
    },

    micDown() {
      return this.mode === "toggle" ? this.toggleLive() : this.startLive();
    },
    micUp() {
      if (this.mode === "hold" && this.state !== "idle") this.stopLive();
    },
    async toggleLive() {
      return this.state === "idle" ? this.startLive() : this.stopLive();
    },
    async startLive() {
      if (this.state !== "idle") return;
      if (!this.buildings.length) return toast("Нет ни одного корпуса — добавьте корпус в разделе «Корпуса»", "warning");
      if (!this.anyOnline) toast("Среди выбранных корпусов нет ни одного в сети", "warning");
      if (!(await this.mic.open())) {
        this.micError = this.mic.error;
        return;
      }
      this.micError = "";
      this.state = "connecting";
      this.link.open({ targets: this.targetIds, chime: this.chime || null });
      clearTimeout(this._watchdog);
      this._watchdog = setTimeout(() => {
        if (this.state === "connecting") {
          this.link.stop();
          this.state = "idle";
          toast("Сервер не открыл сеанс вещания. Проверьте, что страница открыта с того же адреса, что и в настройках.", "error");
        }
      }, CONNECT_TIMEOUT);
    },
    stopLive() {
      clearTimeout(this._watchdog);
      this.link.stop();
      this.state = "idle";
    },

    onButton(event) {
      if (event.type === "pointerdown") {
        if (event.button !== 0) return;
        event.currentTarget.setPointerCapture(event.pointerId);
        this.micDown(event);
      } else if (event.type === "pointerup" || event.type === "pointercancel") {
        this.micUp();
      }
    },

    // --- джинглы ---------------------------------------------------------------------------
    categoryTitle(category) {
      return { bell: "Звонок", jingle: "Джингл", music: "Музыка", alarm: "Тревога" }[category] || category;
    },
    isPlaying(preset) {
      const jingle = app.broadcast && app.broadcast.jingle;
      return !!(jingle && jingle.title === preset.title);
    },
    async playPreset(preset) {
      if (preset.too_long) return toast(`«${preset.title}» слишком длинный для потокового вещания — обрежьте его в аудиотеке`, "warning");
      if (!this.buildings.length) return toast("Нет ни одного корпуса", "warning");
      await run(async () => {
        const result = await post("/api/broadcast/jingle", { sound_id: preset.id, building_ids: this.targetIds });
        const names = (result.delivered || []).map((item) => item.name).join(", ");
        if (names) toast(`«${preset.title}» играет: ${names}` + ((result.no_ip || []).length ? ` (без адреса: ${result.no_ip.join(", ")})` : ""), "ok");
        else toast(`«${preset.title}» не отправлен: нет корпусов в сети`, "error");
      });
    },
    async stopJingle() {
      await run(() => post("/api/broadcast/stop"), null);
    },
  };
}
