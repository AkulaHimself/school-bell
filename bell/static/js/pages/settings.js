// Настройки системы: группа за группой, отправляются только изменённые поля.
import { get, post, put } from "../api.js";
import { download, fmtBytes, fmtUptime, run, toast } from "../ui.js";

const TIMEZONES = [
  "Europe/Kaliningrad", "Europe/Moscow", "Europe/Volgograd", "Europe/Saratov", "Europe/Astrakhan", "Europe/Ulyanovsk",
  "Europe/Samara", "Asia/Yekaterinburg", "Asia/Omsk", "Asia/Novosibirsk", "Asia/Barnaul", "Asia/Tomsk",
  "Asia/Novokuznetsk", "Asia/Krasnoyarsk", "Asia/Irkutsk", "Asia/Chita", "Asia/Yakutsk", "Asia/Vladivostok",
  "Asia/Magadan", "Asia/Sakhalin", "Asia/Srednekolymsk", "Asia/Kamchatka", "Europe/Minsk", "Europe/Kiev",
  "Europe/Chisinau", "Europe/Riga", "Europe/Vilnius", "Europe/Tallinn", "Asia/Almaty", "Asia/Tashkent",
  "Asia/Bishkek", "Asia/Baku", "Asia/Yerevan", "Asia/Tbilisi",
];
const TABS = [
  { id: "system", title: "Система", icon: "tune" },
  { id: "schedule", title: "Расписание", icon: "edit_calendar" },
  { id: "mqtt", title: "MQTT", icon: "router" },
  { id: "stream", title: "Поток звука", icon: "graphic_eq" },
  { id: "media", title: "Медиа", icon: "audio_file" },
  { id: "controller", title: "Контроллеры", icon: "memory" },
  { id: "diag", title: "Диагностика", icon: "monitoring" },
];
// поля, которые сервер вычисляет сам или которые правятся на другой странице — не отправляем
const SKIP = ["server_ip_detected", "ntp_effective", "weekday_templates"];
const SECRETS = { mqtt: ["password"], controller: ["ota_password"] };

export function settingsPage() {
  return {
    tabs: TABS,
    tab: "system",
    data: null,
    original: null,
    saving: {},
    status: null,
    statusError: "",
    timezones: TIMEZONES,
    alarmSound: "",
    alarmOriginal: "",
    _timer: null,

    async init() {
      await this.load();
      await this.loadStatus();
      this._timer = setInterval(() => this.loadStatus(), 10_000);
    },

    destroy() {
      clearInterval(this._timer);
    },

    async load() {
      this.data = await get("/api/settings");
      this.original = JSON.parse(JSON.stringify(this.data));
      this.alarmSound = this.data.schedule.alarm_sound_id === null ? "" : String(this.data.schedule.alarm_sound_id);
      this.alarmOriginal = this.alarmSound;
    },

    async loadStatus() {
      try {
        this.status = await get("/api/system/status");
        this.statusError = "";
      } catch (error) {
        this.statusError = error.message;
      }
    },

    changes(group) {
      const result = {};
      if (!this.data || !this.data[group]) return result;
      for (const [key, value] of Object.entries(this.data[group])) {
        if (key.endsWith("_set") || SKIP.includes(key)) continue;
        const before = this.original[group][key];
        if ((SECRETS[group] || []).includes(key)) {
          if (value === null) result[key] = null;            // очистить
          else if (value !== "") result[key] = value;        // новый; пустая строка = оставить прежний
          continue;
        }
        if (JSON.stringify(value) !== JSON.stringify(before)) result[key] = value;
      }
      return result;
    },
    isDirty(group) {
      if (group === "schedule") {
        return this.alarmSound !== this.alarmOriginal || Object.keys(this.changes(group)).length > 0;
      }
      return Object.keys(this.changes(group)).length > 0;
    },
    async save(group) {
      let changes = this.changes(group);
      if (group === "schedule") {
        changes = { ...changes, alarm_sound_id: this.alarmSound === "" ? null : Number(this.alarmSound) };
        if (JSON.stringify(changes) === JSON.stringify({ alarm_sound_id: this.original.schedule.alarm_sound_id })) {
          return toast("Изменений нет", "info");
        }
      }
      if (!Object.keys(changes).length) return toast("Изменений нет", "info");
      this.saving = { ...this.saving, [group]: true };
      await run(async () => {
        this.data = await put("/api/settings", { [group]: changes });
        this.original = JSON.parse(JSON.stringify(this.data));
        this.alarmOriginal = this.alarmSound;
        toast("Настройки сохранены", "ok");
        await this.loadStatus();
      });
      this.saving = { ...this.saving, [group]: false };
    },
    reset(group) {
      this.data = { ...this.data, [group]: JSON.parse(JSON.stringify(this.original[group])) };
      this.alarmSound = this.alarmOriginal;
    },
    clearSecret(group, key) {
      this.data[group][key] = null;
    },
    secretState(group, key) {
      const value = this.data[group][key];
      if (value === null) return "clear";
      if (value) return "new";
      return this.data[group][`${key}_set`] ? "set" : "empty";
    },
    bytes(value) {
      return fmtBytes(value);
    },
    uptime(value) {
      return fmtUptime(value);
    },
    get rebuildText() {
      const rebuild = this.status && this.status.media_rebuild;
      if (!rebuild) return "";
      return rebuild.running
        ? `Перекодирование аудиотеки: ${rebuild.done} из ${rebuild.total}`
        : rebuild.total ? `Аудиотека перекодирована: ${rebuild.total} файлов` : "";
    },
    async backup() {
      await download("/api/system/backup", "school-bell-backup.db");
    },
    async sync() {
      await run(async () => {
        const result = await post("/api/system/sync");
        const names = (result.delivered || []).map((item) => item.name);
        toast(names.length
          ? `Расписание v${result.version} отправлено: ${names.join(", ")}`
          : "Расписание не отправлено: нет корпусов в сети", names.length ? "ok" : "error");
      });
    },
  };
}
