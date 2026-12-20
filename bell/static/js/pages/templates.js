// Конструктор расписаний: шаблоны дней и сетки звонков.
import { del, get, post, put } from "../api.js";
import { app } from "../store.js";
import { confirmDialog, hms, parseClock, plural, run, showDialog, toast, WEEKDAYS_SHORT } from "../ui.js";

export const KINDS = [["lesson_start", "Начало урока"], ["lesson_end", "Конец урока"], ["break", "Перемена"], ["custom", "Своё событие"]];
export const COLORS = ["#4f6bed", "#2e9e6b", "#c77d2e", "#8a5cc7", "#b5497b", "#1f8fa8", "#b5493a", "#6b7a2e", "#6b6f76", "#d0a02e"];
const DISCARD = { title: "Отменить изменения?", message: "В шаблоне есть несохранённые изменения. Они будут потеряны.", ok: "Отменить изменения", danger: true };

let rowSeq = 0;
const blankDraft = () => ({ loaded: false, name: "", description: "", color: COLORS[0], events: [] });
const newRow = (time = "08:00:00") => ({ _key: ++rowSeq, id: null, time, kind: "lesson_start", sound: "", relay: false, label: "", building_ids: [] });
const snapshot = (value) => JSON.stringify(value);
// в <select> значения — строки: "" — без звука, "builtin" — встроенный звонок, число — id из аудиотеки
const soundToDraft = (id) => (id === null || id === undefined ? "" : id === 0 ? "builtin" : String(id));
const soundToPayload = (sound) => (sound === "" ? null : sound === "builtin" ? 0 : Number(sound));

function usageText(template) {
  const usage = template && template.usage;
  if (!usage || (!usage.dates && !(usage.weekdays || []).length)) return "";
  const parts = [];
  if ((usage.weekdays || []).length) parts.push(usage.weekdays.map((index) => WEEKDAYS_SHORT[index]).join(", "));
  if (usage.dates) parts.push(`${usage.dates} ${plural(usage.dates, ["дата", "даты", "дат"])}`);
  return parts.join(" · ");
}

export function templatesPage() {
  return {
    kinds: KINDS,
    colors: COLORS,
    list: [],
    selectedId: null,
    draft: blankDraft(),
    original: "",
    usage: null,
    saving: false,
    error: "",
    picker: { open: false, index: null },
    gen: { open: false, first: "08:30", count: 7, lesson: 45, breaks: "10, 20, 15, 15, 10, 10", replace: false },
    _onBundle: null,

    async init() {
      await this.reload(false);
      this.$watch("picker.open", (open) => showDialog(this.$refs.pickerDialog, open));
      this.$watch("gen.open", (open) => showDialog(this.$refs.genDialog, open));
      this._onBundle = async () => {
        // что-то изменилось вне редактора (календарь, другой администратор) — перечитываем список
        if (!this.saving && !this.dirty) await this.reload(true);
      };
      window.addEventListener("bell:bundle", this._onBundle);
    },

    destroy() {
      window.removeEventListener("bell:bundle", this._onBundle);
    },

    async reload(keep = true) {
      this.list = await get("/api/templates");
      app.templates = this.list;
      const wanted = keep && this.selectedId ? this.selectedId : null;
      this.adopt(this.list.find((item) => item.id === wanted) || this.list[0] || null);
    },

    /** Берёт шаблон в редактор (копия: список не меняется, пока изменения не сохранены). */
    adopt(template) {
      this.selectedId = template ? template.id : null;
      this.usage = template ? template.usage : null;
      this.error = "";
      if (!template) {
        this.draft = blankDraft();
        this.original = "";
        return;
      }
      this.draft = {
        loaded: true,
        name: template.name,
        description: template.description,
        color: template.color,
        events: template.events.map((event) => ({
          _key: ++rowSeq, id: event.id, time: event.time, kind: event.kind, sound: soundToDraft(event.sound_id),
          relay: event.relay, label: event.label, building_ids: [...event.building_ids],
        })),
      };
      this.original = snapshot(this.draft);
    },

    get template() {
      return this.list.find((item) => item.id === this.selectedId) || null;
    },
    get dirty() {
      return !!(this.draft && this.draft.loaded && snapshot(this.draft) !== this.original);
    },
    get canEdit() {
      return app.can("templates.edit");
    },
    get startSound() {
      const sound = app.sounds.find((item) => item.title === "Стандартный звонок") || app.sounds.find((item) => item.category === "bell");
      return sound ? String(sound.id) : "";
    },
    get endSound() {
      const sound = app.sounds.find((item) => item.title === "Короткий звонок") || app.sounds.find((item) => item.category === "bell");
      return sound ? String(sound.id) : "";
    },
    /** {index: "bad" | "dup"} — строки с ошибками, которые нельзя сохранить. */
    get flags() {
      const result = {};
      if (!this.draft) return result;
      const seen = new Map();
      this.draft.events.forEach((row, index) => {
        const seconds = parseClock(row.time);
        if (seconds === null) {
          result[index] = "bad";
          return;
        }
        if (seen.has(seconds)) {
          result[seen.get(seconds)] = "dup";
          result[index] = "dup";
        } else {
          seen.set(seconds, index);
        }
      });
      return result;
    },
    usageText(template) {
      return usageText(template);
    },
    kindLabel(kind) {
      return (KINDS.find(([key]) => key === kind) || [kind, kind])[1];
    },
    rowTitle(row) {
      return row.label.trim() || this.kindLabel(row.kind);
    },
    buildingsLabel(row) {
      const names = row.building_ids.map((id) => (app.buildings.find((building) => building.id === id) || {}).name || `#${id}`);
      if (!names.length) return "Все корпуса";
      return names.length > 2 ? `${names.slice(0, 2).join(", ")} +${names.length - 2}` : names.join(", ");
    },

    async select(template) {
      if (!template || template.id === this.selectedId) return;
      if (this.dirty && !(await confirmDialog(DISCARD))) return;
      this.adopt(template);
    },

    async create() {
      if (this.dirty && !(await confirmDialog(DISCARD))) return;
      this.selectedId = null;
      this.usage = null;
      this.error = "";
      this.draft = { loaded: true, name: "Новый шаблон", description: "", color: COLORS[this.list.length % COLORS.length], events: [] };
      this.original = "";
    },

    revert() {
      this.adopt(this.selectedId ? this.template || null : null);
    },

    addRow(index = null) {
      const rows = this.draft.events;
      rows.splice(index === null ? rows.length : index + 1, 0, newRow());
    },
    removeRow(index) {
      this.draft.events.splice(index, 1);
    },
    moveRow(index, delta) {
      const rows = this.draft.events;
      const target = index + delta;
      if (target < 0 || target >= rows.length) return;
      const [row] = rows.splice(index, 1);
      rows.splice(target, 0, row);
    },
    sortRows() {
      this.draft.events.sort((a, b) => (parseClock(a.time) ?? 0) - (parseClock(b.time) ?? 0));
    },

    openPicker(index) {
      this.picker.index = index;
      this.picker.open = true;
    },
    get pickerRow() {
      return this.picker.index === null ? null : this.draft.events[this.picker.index];
    },
    togglePickerBuilding(id) {
      const ids = this.pickerRow.building_ids;
      const index = ids.indexOf(id);
      if (index >= 0) ids.splice(index, 1); else ids.push(id);
    },

    // --- генератор «начало / конец урока» ---------------------------------------------
    generate() {
      const breaks = this.gen.breaks.split(/[^0-9]+/).filter(Boolean).map(Number);
      const count = Math.max(1, Math.min(15, Number(this.gen.count) || 1));
      const lesson = Math.max(5, Number(this.gen.lesson) || 45);
      let moment = parseClock(`${this.gen.first}:00`) ?? 8 * 3600 + 1800;
      const rows = [];
      for (let index = 0; index < count; index++) {
        rows.push({ ...newRow(hms(moment)), kind: "lesson_start", label: `Урок ${index + 1} — начало`, sound: this.startSound });
        const end = moment + lesson * 60;
        rows.push({ ...newRow(hms(end)), kind: "lesson_end", label: `Урок ${index + 1} — конец`, sound: this.endSound });
        moment = end + (breaks[index] ?? 10) * 60;
      }
      if (this.gen.replace || !this.draft.events.length) this.draft.events = rows;
      else this.draft.events.push(...rows);
      this.sortRows();
      this.gen.open = false;
    },

    async duplicate() {
      const template = this.template;
      if (!template) return;
      await run(async () => {
        const copy = await post(`/api/templates/${template.id}/duplicate`);
        this.list = await get("/api/templates");
        app.templates = this.list;
        this.adopt(this.list.find((item) => item.id === copy.id) || copy);
        toast(`Создана копия «${copy.name}»`, "ok");
      });
    },

    async remove() {
      const template = this.template;
      if (!template) return;
      const agreed = await confirmDialog({
        title: `Удалить шаблон «${template.name}»?`, message: "Действие нельзя отменить.", ok: "Удалить", danger: true,
      });
      if (!agreed) return;
      await run(async () => {
        try {
          await del(`/api/templates/${template.id}`);
        } catch (error) {
          if (error.code !== "in_use") throw error;
          const forced = await confirmDialog({
            title: "Шаблон ещё используется",
            message: "На него ссылаются дни календаря или дни недели. После удаления эти дни останутся без звонков, пока им не назначат другой шаблон.",
            ok: "Всё равно удалить", danger: true,
          });
          if (!forced) return;
          await del(`/api/templates/${template.id}?force=true`);
        }
        toast(`Шаблон «${template.name}» удалён`, "ok");
        this.selectedId = null;
        await this.reload(false);
      });
    },

    async save() {
      const invalid = Object.keys(this.flags).length;
      if (invalid) {
        this.error = invalid === 1 ? "Одно событие нельзя сохранить: проверьте его время." : `${invalid} событий нельзя сохранить: проверьте время (ЧЧ:ММ:СС, без повторов).`;
        return;
      }
      if (!this.draft.name.trim()) {
        this.error = "Укажите название шаблона";
        return;
      }
      this.error = "";
      const payload = {
        name: this.draft.name.trim(),
        description: this.draft.description,
        color: this.draft.color,
        events: this.draft.events.map((row) => ({
          id: row.id ?? undefined,
          time: hms(parseClock(row.time)),
          kind: row.kind,
          sound_id: soundToPayload(row.sound),
          relay: row.relay,
          label: row.label.trim(),
          building_ids: [...row.building_ids],
        })),
      };
      this.saving = true;
      await run(async () => {
        const saved = this.selectedId
          ? await put(`/api/templates/${this.selectedId}`, payload)
          : await post("/api/templates", payload);
        this.list = await get("/api/templates");
        app.templates = this.list;
        this.adopt(this.list.find((item) => item.id === saved.id) || saved);
        toast("Шаблон сохранён. Контроллеры получат его при следующем обновлении расписания.", "ok");
      });
      this.saving = false;
    },
  };
}
