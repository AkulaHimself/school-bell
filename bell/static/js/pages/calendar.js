// Календарь учебного года: назначение шаблонов по датам, каникулы и праздники, дни недели по умолчанию.
import { del, get, post, put } from "../api.js";
import { app } from "../store.js";
import { confirmDialog, fmtDateLong, isoDate, monthName, parseIsoDate, plural, run, toast, WEEKDAYS_SHORT } from "../ui.js";

const DAY_LABEL = { study: "Учебный день", holidays: "Каникулы", holiday: "Праздничный день", none: "Без звонков" };
const KIND_TITLE = { lesson_start: "Начало урока", lesson_end: "Конец урока", break: "Перемена", custom: "Своё событие" };

export function calendarPage() {
  return {
    weekdaysShort: WEEKDAYS_SHORT,
    data: { days: {}, templates: [], weekday_templates: [null, null, null, null, null, null, null] },
    loaded: false,
    year: 0,
    month: 0,
    monthInput: "",
    selStart: null,
    selEnd: null,
    anchor: null,
    dragging: false,
    action: "study",
    templateId: null,
    note: "",
    weekdays: [null, null, null, null, null, null, null],
    weekdaysOriginal: "[]",
    dayInfo: null,
    dayLoading: false,
    _cache: new Map(),
    _onBundle: null,
    _onUp: null,

    async init() {
      const now = new Date(app.now());
      this.year = now.getFullYear();
      this.month = now.getMonth();
      this.monthInput = `${this.year}-${String(this.month + 1).padStart(2, "0")}`;
      await this.load();
      this._onBundle = () => this.load();
      this._onUp = () => this.dragUp();
      window.addEventListener("bell:bundle", this._onBundle);
      window.addEventListener("pointerup", this._onUp);
      this._onBell = () => { if (this.dayInfo) this.loadDay(); };
      window.addEventListener("bell:bell", this._onBell);
    },

    destroy() {
      window.removeEventListener("bell:bundle", this._onBundle);
      window.removeEventListener("pointerup", this._onUp);
      window.removeEventListener("bell:bell", this._onBell);
    },

    async load() {
      this.data = await get(`/api/calendar?from=${this.year}-01-01&to=${this.year}-12-31`);
      this._cache.clear();
      // при первой загрузке берём дни недели с сервера; дальше — только если пользователь их не правит
      if (!this.loaded || JSON.stringify(this.weekdays) === this.weekdaysOriginal) this.resetWeekdays();
      this.loaded = true;
      if (!this.data.templates.some((item) => item.id === this.templateId)) {
        this.templateId = (this.data.templates[0] || {}).id ?? null;
      }
    },

    resetWeekdays() {
      this.weekdays = this.data.weekday_templates.map((id) => (id === null ? "" : String(id)));
      this.weekdaysOriginal = JSON.stringify(this.weekdays);
    },

    // --- сетка месяца -----------------------------------------------------------------
    get cells() {
      const lead = (new Date(this.year, this.month, 1).getDay() + 6) % 7;          // понедельник — первый
      const length = new Date(this.year, this.month + 1, 0).getDate();
      const total = Math.ceil((lead + length) / 7) * 7;
      return Array.from({ length: total }, (_, index) => {
        const date = new Date(this.year, this.month, 1 - lead + index);
        return { date: isoDate(date), day: date.getDate(), other: date.getMonth() !== this.month };
      });
    },
    get monthTitle() {
      return monthName(this.year, this.month);
    },
    today() {
      return isoDate(new Date(app.now()));
    },
    shift(delta) {
      const date = new Date(this.year, this.month + delta, 1);
      this.year = date.getFullYear();
      this.month = date.getMonth();
      this.monthInput = `${this.year}-${String(this.month + 1).padStart(2, "0")}`;
      this.load();
    },
    goToday() {
      const now = new Date(app.now());
      this.year = now.getFullYear();
      this.month = now.getMonth();
      this.monthInput = `${this.year}-${String(this.month + 1).padStart(2, "0")}`;
      this.load();
    },
    goMonth() {
      const [year, month] = this.monthInput.split("-").map(Number);
      if (!year || !month) return;
      this.year = year;
      this.month = month - 1;
      this.load();
    },
    template(id) {
      return this.data.templates.find((item) => item.id === id) || { id, name: "Шаблон удалён", color: "#9aa0a6" };
    },

    /** Как прозвенит дата: явная запись из календаря или шаблон дня недели. */
    info(date) {
      if (!this._cache.has(date)) this._cache.set(date, this.resolve(date));
      return this._cache.get(date);
    },
    resolve(date) {
      const day = parseIsoDate(date);
      if (day.getFullYear() !== this.year) return { type: "unknown" };
      const explicit = this.data.days[date];
      if (explicit) {
        if (explicit.day_type !== "study") return { type: explicit.day_type, note: explicit.note, explicit: true };
        return { type: "study", template: this.template(explicit.template_id), note: explicit.note, explicit: true };
      }
      const id = this.data.weekday_templates[(day.getDay() + 6) % 7];
      if (!id) return { type: "none", explicit: false };
      return { type: "study", template: this.template(id), explicit: false };
    },

    cellClass(cell) {
      const info = this.info(cell.date);
      return {
        other: cell.other,
        today: cell.date === this.today(),
        selected: this.inSelection(cell.date),
        holidays: info.type === "holidays",
        holiday: info.type === "holiday",
        explicit: info.explicit,
      };
    },

    // --- выделение --------------------------------------------------------------------
    get range() {
      if (!this.selStart) return [];
      const [from, to] = [this.selStart, this.selEnd || this.selStart].sort();
      const dates = [];
      for (let date = parseIsoDate(from); isoDate(date) <= to; date.setDate(date.getDate() + 1)) {
        dates.push(isoDate(date));
      }
      return dates;
    },
    get rangeCount() {
      return this.range.length;
    },
    get rangeText() {
      const range = this.range;
      if (!range.length) return "";
      if (range.length === 1) return fmtDateLong(range[0]);
      return `${fmtDateLong(range[0])} — ${fmtDateLong(range[range.length - 1])}`;
    },
    get single() {
      return !!this.selStart && this.selStart === (this.selEnd || this.selStart);
    },
    inSelection(date) {
      const range = this.range;
      return range.length > 0 && date >= range[0] && date <= range[range.length - 1];
    },
    cellDown(date, event) {
      if (event.button !== 0) return;
      if (event.shiftKey && this.anchor && this.anchor !== date) {
        this.selStart = this.anchor;
        this.selEnd = date;
      } else {
        this.selStart = date;
        this.selEnd = date;
        this.anchor = date;
      }
      this.dragging = true;
      this.dayInfo = null;
    },
    dragTo(date) {
      if (this.dragging) this.selEnd = date;
    },
    dragUp() {
      if (!this.dragging) return;
      this.dragging = false;
      if (this.single) this.loadDay();
    },
    clearSelection() {
      this.selStart = this.selEnd = this.anchor = null;
      this.dayInfo = null;
    },
    get hasExplicit() {
      return this.range.some((date) => !!this.data.days[date]);
    },

    longDate(value) {
      return fmtDateLong(value);
    },
    daysWord(count) {
      return plural(count, ["день", "дня", "дней"]);
    },

    async loadDay() {
      const date = this.selStart;
      this.dayLoading = true;
      try {
        const info = await get(`/api/calendar/day/${date}`);
        if (this.selStart === date) this.dayInfo = info;
      } catch (error) {
        this.dayInfo = null;
      } finally {
        this.dayLoading = false;
      }
    },

    // --- массовое назначение ------------------------------------------------------------
    get canEdit() {
      return app.can("calendar.edit");
    },
    get canSync() {
      return app.can("calendar.edit") || app.can("nodes.manage");
    },
    eventTitle(event) {
      return event.label || KIND_TITLE[event.kind] || event.kind;
    },
    async apply() {
      const dates = this.range;
      if (!dates.length) return toast("Сначала выберите дни в календаре", "warning");
      if (this.action === "study" && !this.templateId) return toast("Создайте шаблон расписания — сейчас их нет", "warning");
      const type = this.action;
      await run(async () => {
        const result = await put("/api/calendar/range", {
          dates,
          day_type: type,
          template_id: type === "study" ? Number(this.templateId) : null,
          note: this.note.trim() || null,
        });
        toast(`${DAY_LABEL[type]}: ${result.updated} ${plural(result.updated, ["день", "дня", "дней"])} — готово. Не забудьте отправить расписание на контроллеры.`, "ok");
        this.note = "";
        await this.load();
      });
    },
    async clearDays() {
      const dates = this.range;
      if (!dates.length) return;
      const agreed = await confirmDialog({
        title: "Снять явную настройку?",
        message: `Для ${dates.length} ${plural(dates.length, ["выбранного дня", "выбранных дней", "выбранных дней"])} вернутся шаблоны дней недели по умолчанию.`,
        ok: "Снять настройку",
      });
      if (!agreed) return;
      await run(async () => {
        await del("/api/calendar/range", { dates });
        toast("Явные настройки сняты", "ok");
        await this.load();
      });
    },
    get weekdaysDirty() {
      return JSON.stringify(this.weekdays) !== this.weekdaysOriginal;
    },
    async saveWeekdays() {
      await run(async () => {
        await put("/api/calendar/defaults", {
          weekday_templates: this.weekdays.map((value) => (value === "" ? null : Number(value))),
        });
        toast("Дни недели по умолчанию сохранены", "ok");
        await this.load();
      });
    },
    resetWeekdaysEdit() {
      this.resetWeekdays();
    },

    async sync() {
      await run(async () => {
        const result = await post("/api/system/sync");
        const delivered = (result.delivered || []).map((item) => item.name);
        const offline = (result.offline || []).map((item) => item.name);
        if (delivered.length) {
          toast(`Расписание v${result.version} отправлено: ${delivered.join(", ")}` + (offline.length ? `. Офлайн: ${offline.join(", ")}` : ""), offline.length ? "warning" : "ok");
        } else {
          toast("Расписание не отправлено: нет корпусов в сети", "error");
        }
        this.lastSync = result.ts;
      });
    },
  };
}
