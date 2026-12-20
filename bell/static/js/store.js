// Общее состояние панели (Alpine.store «app»): сессия, маршруты, справочники, поток событий SSE.
import Alpine from "../vendor/alpine.min.js";
import { get, post } from "./api.js";

export const NAV = [
  { id: "dashboard", title: "Дашборд", icon: "space_dashboard", perm: "dashboard.view" },
  { id: "broadcast", title: "Вещание", icon: "mic", perm: "broadcast.use" },
  { id: "templates", title: "Шаблоны", icon: "edit_calendar", perm: "templates.view" },
  { id: "calendar", title: "Календарь", icon: "calendar_month", perm: "calendar.view" },
  { id: "sounds", title: "Аудиотека", icon: "library_music", perm: "sounds.view" },
  { id: "buildings", title: "Корпуса", icon: "domain", perm: "nodes.view" },
  { id: "logs", title: "Журнал", icon: "receipt_long", perm: "logs.view" },
  { id: "access", title: "Доступ", icon: "manage_accounts", perm: "users.manage" },
  { id: "settings", title: "Настройки", icon: "settings", perm: "settings.manage" },
];

// права, при любом из которых сервер отдаёт поток событий (см. bell/api/system.py)
const LIVE_PERMS = ["dashboard.view", "nodes.view", "logs.view", "calendar.view", "templates.view",
  "sounds.view", "broadcast.use", "settings.manage", "users.manage"];
const LIVE_EVENTS = ["log", "node", "ack", "command", "mqtt", "emergency", "broadcast", "bundle", "bell"];

// Хранилище сразу оборачивается в реактивный прокси: страницы импортируют его и меняют напрямую.
let stream = null;              // EventSource потока событий (в реактивном состоянии ему делать нечего)

export const app = Alpine.reactive({
  booted: false,
  user: null,
  meta: { version: "", needs_setup: false, school_name: "Школьный звонок" },
  page: "login",
  title: "",
  drawerOpen: false,

  buildings: [],
  templates: [],
  sounds: [],
  nodes: [],
  emergency: null,
  broadcast: null,
  mqtt: { connected: false, error: null },
  online: false,                 // поток событий SSE открыт
  clockOffset: 0,                // время сервера минус время этого компьютера, мс
  logs: [],                      // «хвост» журнала в реальном времени
  revision: {},                  // счётчики событий: страницы следят за нужными

  can(perm) {
    const list = (this.user && this.user.permissions) || [];
    return list.includes("*") || list.includes(perm);
  },
  get nav() {
    return NAV.filter((item) => this.can(item.perm));
  },
  get schoolName() {
    return (this.meta && this.meta.school_name) || "Школьный звонок";
  },
  get onlineCount() {
    return this.nodes.filter((node) => node.online && !node.unknown).length;
  },
  now() {
    return Date.now() + this.clockOffset;
  },

  // --- запуск -------------------------------------------------------------------
  async boot() {
    try {
      this.meta = await get("/api/meta");
      this.user = await get("/api/auth/me");
    } catch (error) {
      this.user = null;
      if (!this.meta) this.meta = { version: "", needs_setup: false, school_name: "Школьный звонок" };
    }
    this.booted = true;
    window.addEventListener("hashchange", () => this.route());
    window.addEventListener("bell:unauthorized", () => this.sessionLost());
    if (this.user) await this.afterLogin();
    this.route();
  },

  async afterLogin() {
    await this.loadCommon();
    this.connect();
  },

  async loadCommon() {
    let buildings = [];
    try {
      [buildings, this.templates, this.sounds] = await Promise.all([
        get("/api/buildings"), get("/api/templates"), get("/api/sounds")]);
    } catch (error) {
      if (error.status !== 403) throw error;
    }
    this.buildings = buildings;
    this.syncNodes(buildings);
    this.revision.lists = (this.revision.lists || 0) + 1;
  },

  async reloadBuildings() {
    this.buildings = await get("/api/buildings");
    this.syncNodes(this.buildings);
    this.revision.lists = (this.revision.lists || 0) + 1;
  },

  /** Состояние корпусов из справочника: сервер прикладывает к каждому корпусу свежий статус контроллера. */
  syncNodes(buildings) {
    const known = new Map(this.nodes.filter((node) => node.unknown).map((node) => [node.node_id, node]));
    this.nodes = buildings.map((building) => building.status || {
      building_id: building.id, node_id: building.node_id, name: building.name, unknown: false,
      enabled: building.enabled, online: false, never_seen: true, ip: building.ip,
      audio_enabled: building.audio_enabled, playing: "idle",
    });
    for (const node of known.values()) this.nodes.push(node);
    this.sortNodes();
    this.revision.building = (this.revision.building || 0) + 1;
  },

  async reloadLists() {
    [this.templates, this.sounds] = await Promise.all([get("/api/templates"), get("/api/sounds")]);
    this.revision.lists = (this.revision.lists || 0) + 1;
  },

  async login(username, password) {
    this.user = await post("/api/auth/login", { username, password });
    this.meta = await get("/api/meta");
    await this.afterLogin();
    this.route();
  },

  async logout() {
    try {
      await post("/api/auth/logout");
    } catch (error) {
      /* сессия всё равно закрыта на этой стороне */
    }
    this.reset();
    this.go("login");
  },

  sessionLost() {
    if (!this.user) return;
    this.reset();
    this.route();
    window.dispatchEvent(new CustomEvent("bell:toast", { detail: {
      message: "Сессия истекла — войдите снова.", type: "warning" } }));
  },

  reset() {
    this.disconnect();
    this.user = null;
    this.buildings = [];
    this.templates = [];
    this.sounds = [];
    this.nodes = [];
    this.emergency = null;
    this.broadcast = null;
    this.logs = [];
  },

  // --- маршруты -------------------------------------------------------------------
  route() {
    const wanted = location.hash.replace(/^#\/?/, "").split(/[?&]/)[0];
    let page = wanted || (this.user ? "dashboard" : "login");
    if (!this.user) {
      page = this.meta && this.meta.needs_setup ? "setup" : "login";
    } else if (page === "login" || page === "setup") {
      page = "dashboard";
    } else if (!NAV.some((item) => item.id === page && this.can(item.perm))) {
      page = this.nav.length ? this.nav[0].id : "noperm";
    }
    this.page = page;
    this.drawerOpen = false;
    const item = NAV.find((entry) => entry.id === page);
    this.title = item ? item.title : "";
    document.title = item ? `${item.title} — ${this.schoolName}` : this.schoolName;
    const target = "#/" + page;
    if (location.hash !== target) history.replaceState(null, "", target);
  },

  go(page) {
    if (this.page === page) return;
    location.hash = "#/" + page;
  },

  // --- поток событий ----------------------------------------------------------------
  connect() {
    this.disconnect();
    if (!LIVE_PERMS.some((perm) => this.can(perm))) return;
    const source = new EventSource("/api/events");
    source.addEventListener("hello", (event) => {
      this.clockOffset = (JSON.parse(event.data).server_time_ms || 0) - Date.now();
      this.online = true;
      window.dispatchEvent(new CustomEvent("bell:hello"));
    });
    for (const name of LIVE_EVENTS) {
      source.addEventListener(name, (event) => this.handle(name, JSON.parse(event.data)));
    }
    source.onerror = () => {
      this.online = false;
    };
    source.onopen = () => {
      this.online = true;
    };
    stream = source;
  },

  disconnect() {
    if (stream) stream.close();
    stream = null;
    this.online = false;
  },

  handle(event, data) {
    this.revision[event] = (this.revision[event] || 0) + 1;
    if (event === "node") this.applyNode(data);
    else if (event === "emergency") this.emergency = data;
    else if (event === "broadcast") this.broadcast = data;
    else if (event === "mqtt") this.mqtt = { ...this.mqtt, ...data };
    else if (event === "log") {
      this.logs.unshift(data);
      if (this.logs.length > 200) this.logs.length = 200;
    }
    window.dispatchEvent(new CustomEvent("bell:" + event, { detail: data }));
  },

  applyNode(node) {
    const index = this.nodes.findIndex((item) => item.node_id === node.node_id);
    if (index >= 0) this.nodes.splice(index, 1, node);
    else this.nodes.push(node);
    this.sortNodes();
  },

  sortNodes() {
    const order = new Map(this.buildings.map((building, index) => [building.node_id, index]));
    this.nodes.sort((a, b) => (order.get(a.node_id) ?? 1e9) - (order.get(b.node_id) ?? 1e9));
  },

  nodeFor(buildingId) {
    return this.nodes.find((node) => node.building_id === buildingId) || null;
  },

  isOnline(buildingId) {
    const node = this.nodeFor(buildingId);
    return !!(node && node.online && !node.unknown);
  },
});

Alpine.store("app", app);
