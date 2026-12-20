// Дашборд: корпуса и их состояние, ближайший звонок, ручной звонок, экстренные режимы.
import { get, post } from "../api.js";
import { app } from "../store.js";
import { closeDialog, confirmDialog, fmtAgo, fmtDateTime, fmtUptime, run, showDialog, toast } from "../ui.js";

const PLAYING = { idle: "тишина", live: "живое вещание", jingle: "джингл", bell: "звонок", alarm: "тревога" };
const EVENT_STATUS = { pending: "ожидает", fired: "прозвенел", missed: "пропущен", skipped: "отменён" };
const EVENT_ICONS = { lesson_start: "notifications_active", lesson_end: "notifications", break: "schedule", custom: "campaign" };
const STALE_MS = 30_000;          // панель обновляется сама, даже если поток событий недоступен

function reportResult(result, okText) {
  if (!result) return;
  const names = (result.delivered || []).map((item) => item.name).join(", ");
  const offline = (result.offline || []).map((item) => item.name).join(", ");
  if (names) {
    toast(`${okText}: ${names}` + (offline ? `. Офлайн: ${offline}` : ""), offline ? "warning" : "ok");
  } else {
    const failed = result.failed && result.failed.length ? `. ${result.failed.map((item) => item.error || item.name).join("; ")}` : "";
    toast(`${okText} не отправлен: ${result.error || "нет ни одного корпуса в сети"}${failed}`, "error");
  }
}

export function dashboardPage() {
  return {
    data: null,
    loading: false,
    loadedAt: 0,
    tick: 0,
    loadError: "",
    bell: { open: false, ids: [], all: true, sound_id: null, relay: false, busy: false, error: "" },
    silence: { open: false, minutes: 60, busy: false, error: "" },
    details: null,
    detailsBusy: false,
    _timer: null,
    _onEvent: null,

    async init() {
      this._reload = () => this.load();
      window.addEventListener("bell:hello", this._reload);
      for (const name of ["bell", "bundle", "emergency"]) window.addEventListener("bell:" + name, this._reload);
      await this.load();
      this.$watch("bell.open", (open) => showDialog(this.$refs.bellDialog, open));
      this.$watch("silence.open", (open) => showDialog(this.$refs.silenceDialog, open));
      this.$watch("details", (node) => showDialog(this.$refs.detailsDialog, !!node));
      this._timer = setInterval(() => {
        this.tick += 1;
        if (Date.now() - this.loadedAt > STALE_MS) this.load();
      }, 1000);
    },

    destroy() {
      clearInterval(this._timer);
      window.removeEventListener("bell:hello", this._reload);
      for (const name of ["bell", "bundle", "emergency"]) window.removeEventListener("bell:" + name, this._reload);
    },

    async load() {
      if (this.loading) return;
      this.loading = true;
      try {
        this.data = await get("/api/dashboard");
        this.loadedAt = Date.now();
        this.loadError = "";
        const data = this.data;
        app.emergency = data.emergency;
        app.broadcast = data.broadcast;
        app.mqtt = { connected: data.mqtt_connected, error: data.mqtt_error };
        data.nodes.forEach((node) => app.applyNode(node));
        if (this.details) this.details = app.nodeFor(this.details.building_id) || this.details;
      } catch (error) {
        this.loadError = error.status === 403 ? "" : error.message;
      } finally {
        this.loading = false;
      }
    },

    // --- производные величины --------------------------------------------------------
    get now() {
      this.tick;
      return app.now();
    },
    get buildings() {
      return app.nodes.filter((node) => !node.unknown);
    },
    get unknown() {
      return app.nodes.filter((node) => node.unknown);
    },
    get next() {
      return this.data ? this.data.next : null;
    },
    get today() {
      return this.data ? this.data.today : null;
    },
    get emergency() {
      return app.emergency || (this.data && this.data.emergency) || { silence_active: false, alarm_active: false };
    },
    get broadcast() {
      return app.broadcast || (this.data && this.data.broadcast) || { live: null, jingle: null };
    },
    get todayLabel() {
      const today = this.today;
      if (!today) return "";
      if (today.day_type === "holidays") return "Каникулы";
      if (today.day_type === "holiday") return "Праздничный день";
      if (today.day_type === "study") return today.template_name || "Учебный день";
      return "Без звонков";
    },
    get countdown() {
      const next = this.next;
      if (!next) return "";
      const left = Math.max(0, Math.floor((Date.parse(next.at) - this.now) / 1000));
      const days = Math.floor(left / 86400);
      const clock = `${String(Math.floor(left % 86400 / 3600)).padStart(2, "0")}:${String(Math.floor(left % 3600 / 60)).padStart(2, "0")}:${String(left % 60).padStart(2, "0")}`;
      return days ? `${days} дн. ${clock}` : clock;
    },
    ago(node) {
      this.tick;
      if (!node.last_seen) return null;
      return Math.max(0, (this.now - Date.parse(node.last_seen)) / 1000);
    },
    playing(node) {
      return PLAYING[node.playing] || node.playing || "—";
    },
    statusLabel(event) {
      return EVENT_STATUS[event.status] || event.status;
    },
    isNext(event) {
      const next = this.next;
      if (!next || !next.today) return false;
      const [hours, minutes, seconds] = next.time.split(":").map(Number);
      return event.t === hours * 3600 + minutes * 60 + seconds;
    },

    // --- ручной звонок ----------------------------------------------------------------
    openBell() {
      const bellSound = app.sounds.find((sound) => sound.category === "bell" && sound.is_system)
        || app.sounds.find((sound) => sound.category === "bell");
      this.bell = {
        open: true, busy: false, error: "", relay: false,
        sound_id: bellSound ? bellSound.id : null,
        all: true,
        ids: app.buildings.filter((building) => building.enabled).map((building) => building.id),
      };
    },
    soundOption(sound) {
      return `${sound.title} · ${(sound.duration / 1000).toFixed(1).replace(".", ",")} с`;
    },
    toggleBellBuilding(id) {
      const ids = this.bell.ids;
      const index = ids.indexOf(id);
      if (index >= 0) ids.splice(index, 1); else ids.push(id);
      this.bell.all = ids.length === app.buildings.filter((building) => building.enabled).length;
    },
    setBellAll(value) {
      this.bell.all = value;
      this.bell.ids = value ? app.buildings.filter((building) => building.enabled).map((building) => building.id) : [];
    },
    get bellTargets() {
      return app.buildings.filter((building) => building.enabled && this.bell.ids.includes(building.id));
    },
    async ringBell(force = false) {
      if (!this.bell.ids.length) {
        this.bell.error = "Выберите хотя бы один корпус";
        return;
      }
      this.bell.busy = true;
      this.bell.error = "";
      try {
        const result = await post("/api/dashboard/bell", {
          building_ids: this.bell.ids, sound_id: this.bell.sound_id, relay: this.bell.relay, force,
        });
        this.bell.open = false;
        reportResult(result, "Звонок отправлен");
        await this.load();
      } catch (error) {
        if (error.code === "silence" && !force) {
          const until = error.silence_until ? fmtDateTime(error.silence_until) : "";
          const agreed = await confirmDialog({
            title: "Включён режим «Тишина»",
            message: `Автоматические звонки отключены${until ? ` до ${until}` : ""}. Подать звонок принудительно?`,
            ok: "Позвонить принудительно", danger: true,
          });
          if (agreed) return this.ringBell(true);
          this.bell.error = "Звонок отменён: действует режим «Тишина»";
        } else {
          this.bell.error = error.message;
        }
      } finally {
        this.bell.busy = false;
      }
    },

    // --- экстренные режимы --------------------------------------------------------------
    openSilence() {
      this.silence.open = true;
      this.silence.error = "";
    },
    async applySilence() {
      this.silence.busy = true;
      this.silence.error = "";
      const minutes = Number(this.silence.minutes);
      const until = minutes > 0 ? new Date(app.now() + minutes * 60_000).toISOString() : null;
      await run(async () => {
        await post("/api/dashboard/emergency", { mode: "silence", active: true, until });
        toast(minutes > 0
          ? `Режим «Тишина» включён на ${minutes} мин`
          : "Режим «Тишина» включён до конца дня", "ok");
        this.silence.open = false;
        await this.load();
      });
      this.silence.busy = false;
    },
    async cancelSilence() {
      const agreed = await confirmDialog({
        title: "Отключить режим «Тишина»?",
        message: "Автоматические звонки по расписанию возобновятся.", ok: "Отключить",
      });
      if (!agreed) return;
      await run(async () => {
        await post("/api/dashboard/emergency", { mode: "silence", active: false });
        toast("Режим «Тишина» отключён", "ok");
        await this.load();
      });
    },
    async toggleAlarm() {
      const active = this.emergency.alarm_active;
      const agreed = await confirmDialog(active ? {
        title: "Снять тревогу?",
        message: "Сигнал тревоги во всех корпусах будет остановлен.", ok: "Снять тревогу",
      } : {
        title: "Включить тревогу?",
        message: "Во всех корпусах включится сигнал тревоги. Он будет звучать, пока его не снимут.",
        ok: "Включить тревогу", danger: true,
      });
      if (!agreed) return;
      await run(async () => {
        await post("/api/dashboard/emergency", { mode: "alarm", active: !active });
        toast(active ? "Тревога снята" : "Тревога включена", active ? "ok" : "warning");
        await this.load();
      });
    },

    // --- карточка корпуса: подробности и действия -------------------------------------
    openDetails(node) {
      this.details = node;
    },
    closeDetails() {
      closeDialog(this.$refs.detailsDialog);
    },
    editBuilding(node) {
      this.closeDetails();
      window.dispatchEvent(new CustomEvent("bell:edit-building", { detail: app.buildings.find((b) => b.id === node.building_id) || null }));
    },
    addBuilding() {
      window.dispatchEvent(new CustomEvent("bell:edit-building", { detail: null }));
    },
    async nodeAction(action, options = {}) {
      const node = this.details;
      if (!node) return;
      this.detailsBusy = true;
      try {
        if (action === "restart") {
          const agreed = await confirmDialog({
            title: "Перезагрузить контроллер?",
            message: `Контроллер «${node.name}» будет недоступен около минуты.`, ok: "Перезагрузить", danger: true,
          });
          if (!agreed) return;
        }
        const result = await post(`/api/buildings/${node.building_id}/${action}`, options);
        const titles = { test: "Пробный звонок отправлен", sync: "Расписание отправлено", restart: "Команда перезагрузки отправлена", relay: "Команда реле отправлена" };
        reportResult(result, titles[action] || "Команда отправлена");
        await this.load();
      } catch (error) {
        toast(error.message, "error");
      } finally {
        this.detailsBusy = false;
      }
    },
    uptime(node) {
      return fmtUptime(node.uptime);
    },
    cacheFree(node) {
      return node.cache_free ? `${Math.round(node.cache_free / 1024)} КБ` : "—";
    },
    lastAck(node) {
      return node.last_ack ? `${node.last_ack.type} · ${node.last_ack.ok ? "успешно" : "ошибка"}` : "—";
    },
    agoText(seconds) {
      return seconds === null ? "ни разу не выходил на связь" : fmtAgo(seconds);
    },
  };
}
