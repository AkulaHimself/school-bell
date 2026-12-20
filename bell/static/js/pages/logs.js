// Журнал событий: фильтры, поиск, обновление в реальном времени, выгрузка в CSV.
import { del, get } from "../api.js";
import { app } from "../store.js";
import { confirmDialog, download, fmtDateTime, isoDate, run, toast } from "../ui.js";

const LEVELS = [["", "Любая важность"], ["info", "Информация"], ["warning", "Предупреждение"], ["error", "Ошибка"]];
const SOURCES = [["", "Все источники"], ["server", "Сервер"], ["controller", "Контроллер корпуса"]];
const LEVEL_ICONS = { info: "info", warning: "warning", error: "error" };

export function logsPage() {
  return {
    levels: LEVELS,
    sources: SOURCES,
    levelIcons: LEVEL_ICONS,
    items: [],
    total: 0,
    page: 1,
    pages: 1,
    pageSize: 50,
    loading: false,
    live: true,
    expanded: null,
    facets: { categories: {}, levels: [], buildings: [] },
    filters: { from: "", to: "", category: "", level: "", building_id: "", source: "", q: "" },
    _onLog: null,
    _timer: null,

    async init() {
      this.filters.from = isoDate(new Date(app.now()));
      this.filters.to = this.filters.from;
      try {
        this.facets = await get("/api/logs/facets");
      } catch (error) {
        /* без фасетов фильтры просто будут пустыми */
      }
      await this.load();
      this.$watch("filters.q", () => this.apply());
      this._onLog = () => {
        if (!this.live || this.page !== 1) return;
        clearTimeout(this._timer);
        this._timer = setTimeout(() => this.load(), 600);
      };
      window.addEventListener("bell:log", this._onLog);
    },

    destroy() {
      clearTimeout(this._timer);
      window.removeEventListener("bell:log", this._onLog);
    },

    query() {
      const params = new URLSearchParams();
      for (const [key, value] of Object.entries(this.filters)) if (value) params.set(key, value);
      params.set("page", String(this.page));
      params.set("page_size", String(this.pageSize));
      return params.toString();
    },
    async load() {
      this.loading = true;
      try {
        const data = await get(`/api/logs?${this.query()}`);
        this.items = data.items;
        this.total = data.total;
        this.pages = data.pages;
      } catch (error) {
        toast(error.message, "error");
      } finally {
        this.loading = false;
      }
    },
    apply() {
      this.page = 1;
      this.expanded = null;
      this.load();
    },
    reset() {
      this.filters = { from: "", to: "", category: "", level: "", building_id: "", source: "", q: "" };
      this.apply();
    },
    goPage(page) {
      if (page < 1 || page > this.pages || page === this.page) return;
      this.page = page;
      this.expanded = null;
      this.load();
    },
    get pagesList() {
      const result = [];
      for (let number = 1; number <= this.pages; number += 1) {
        if (this.pages <= 9 || Math.abs(number - this.page) <= 2 || number === 1 || number === this.pages) result.push(number);
        else if (result[result.length - 1] !== "…") result.push("…");
      }
      return result;
    },
    get hasFilters() {
      return Object.entries(this.filters).some(([key, value]) => value && !(key === "from" || key === "to"));
    },
    categoryTitle(code) {
      return (this.facets.categories || {})[code] || code;
    },
    time(value) {
      return fmtDateTime(value);
    },
    detailsText(item) {
      return item.details ? JSON.stringify(item.details, null, 2) : "";
    },
    exportCsv() {
      const params = new URLSearchParams();
      for (const [key, value] of Object.entries(this.filters)) if (value) params.set(key, value);
      download(`/api/logs/export?${params.toString()}`, "school-bell-log.csv");
    },
    async clear() {
      const agreed = await confirmDialog({
        title: "Очистить журнал?",
        message: `Будут удалены все записи (${this.total} в текущей выборке и остальные за всё время). Действие нельзя отменить.`,
        ok: "Очистить журнал", danger: true,
      });
      if (!agreed) return;
      await run(async () => {
        await del("/api/logs");
        toast("Журнал событий очищен", "ok");
        await this.load();
      });
    },
  };
}
