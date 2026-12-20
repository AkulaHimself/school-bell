// Корень панели: маршрутизация, меню, тема, общие диалоги. Загружается последним и запускает Alpine.
import Alpine from "../vendor/alpine.min.js";
import { icons } from "./icons.js";
import { NAV, app } from "./store.js";
import { dismissToast, initials, settleConfirm, showDialog, toast } from "./ui.js";
import { post, put } from "./api.js";
import { dashboardPage } from "./pages/dashboard.js";
import { broadcastPage } from "./pages/broadcast.js";
import { templatesPage } from "./pages/templates.js";
import { calendarPage } from "./pages/calendar.js";
import { soundsPage } from "./pages/sounds.js";
import { buildingsPage } from "./pages/buildings.js";
import { logsPage } from "./pages/logs.js";
import { accessPage } from "./pages/access.js";
import { settingsPage } from "./pages/settings.js";
import { loginPage, setupPage } from "./pages/session.js";

// страницы доступны разметке по имени: x-data="DashboardPage"
Object.assign(window, {
  DashboardPage: dashboardPage, BroadcastPage: broadcastPage, TemplatesPage: templatesPage,
  CalendarPage: calendarPage, SoundsPage: soundsPage, BuildingsPage: buildingsPage,
  LogsPage: logsPage, AccessPage: accessPage, SettingsPage: settingsPage,
  LoginPage: loginPage, SetupPage: setupPage,
});

// <span class="ico" x-icon="'home'"></span> — иконка Material Symbols как inline-SVG
Alpine.directive("icon", (element, { expression }, { evaluate, effect }) => {
  effect(() => {
    const name = evaluate(expression);
    element.innerHTML = icons[name] ? `<svg viewBox="0 -960 960 960" aria-hidden="true">${icons[name]}</svg>` : "";
  });
});

const THEME_KEY = "bell-theme";

function applyTheme(mode) {
  const dark = mode === "dark" || (mode !== "light" && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
}

const newBuilding = (count) => ({
  name: `Корпус ${count + 1}`, node_id: "", ip: "", description: "",
  enabled: true, audio_enabled: true, relay_enabled: false, relay_ms: 800, volume: 80,
});
const freshProfile = () => ({ open: false, busy: false, error: "", current_password: "", new_password: "", again: "" });

Alpine.data("bellApp", () => ({
  nav: NAV,
  menuOpen: false,
  menuStyle: "",
  theme: "auto",
  building: { open: false, busy: false, error: "", id: null, form: newBuilding(0) },
  profile: freshProfile(),

  init() {
    try {
      this.theme = localStorage.getItem(THEME_KEY) || "auto";
    } catch (error) {
      this.theme = "auto";
    }
    applyTheme(this.theme);
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => applyTheme(this.theme));
    this.$watch("$store.ui.confirmState", (value) => showDialog(this.$refs.confirmDialog, !!value));
    this.$watch("building.open", (open) => showDialog(this.$refs.buildingDialog, open));
    this.$watch("profile.open", (open) => showDialog(this.$refs.profileDialog, open));
    window.addEventListener("bell:edit-building", (event) => this.openBuilding(event.detail));
    app.boot();
  },

  get offlineCount() {
    return app.nodes.filter((node) => !node.unknown && !node.online).length;
  },
  get emergencyActive() {
    const state = app.emergency;
    return !!(state && (state.alarm_active || state.silence_active));
  },
  initials(name) {
    return initials(name);
  },
  themeIcon() {
    return { light: "light_mode", dark: "dark_mode", auto: "contrast" }[this.theme] || "contrast";
  },
  setTheme(mode) {
    this.theme = mode;
    try {
      localStorage.setItem(THEME_KEY, mode);
    } catch (error) {
      /* приватный режим — тема сохранится только до перезагрузки */
    }
    applyTheme(mode);
  },
  toggleMenu(event) {
    if (this.menuOpen) {
      this.menuOpen = false;
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    this.menuStyle = `top: ${rect.bottom + 6}px; right: ${Math.max(8, window.innerWidth - rect.right)}px; left: auto;`;
    this.menuOpen = true;
  },
  dismiss(id) {
    dismissToast(id);
  },
  toastAction(item) {
    if (item.action && item.action.onClick) item.action.onClick();
    dismissToast(item.id);
  },
  confirmOk() {
    settleConfirm(true);
  },
  confirmCancel() {
    settleConfirm(false);
  },
  confirmClosed() {
    // closed programmatically (Esc в браузере без открытого диалога, потеря фокуса) — считаем отказом
    settleConfirm(false);
  },
  async logout() {
    this.menuOpen = false;
    await app.logout();
  },

  // --- добавить / изменить корпус (общий диалог для дашборда и страницы «Корпуса») ---
  openBuilding(building) {
    this.building = {
      open: true, busy: false, error: "", id: building ? building.id : null,
      form: building ? {
        name: building.name, node_id: building.node_id, ip: building.ip || "", description: building.description || "",
        enabled: building.enabled, audio_enabled: building.audio_enabled, relay_enabled: building.relay_enabled,
        relay_ms: building.relay_ms, volume: building.volume,
      } : newBuilding(app.buildings.length),
    };
  },
  async saveBuilding() {
    const state = this.building;
    const body = {
      ...state.form,
      node_id: state.form.node_id.trim() || null,
      ip: state.form.ip.trim() || null,
      description: state.form.description.trim(),
    };
    state.busy = true;
    state.error = "";
    try {
      if (state.id) await put(`/api/buildings/${state.id}`, body);
      else await post("/api/buildings", body);
      state.open = false;
      await app.reloadBuildings();
      window.dispatchEvent(new CustomEvent("bell:building-saved"));
      toast(state.id ? "Корпус изменён — настройки отправлены контроллеру" : "Корпус добавлен. Пропишите токен в контроллере — кнопка «Токен» на карточке.", "ok");
    } catch (error) {
      state.error = error.message;
    } finally {
      state.busy = false;
    }
  },

  // --- смена пароля ---
  openProfile() {
    this.menuOpen = false;
    this.profile = { ...freshProfile(), open: true };
  },
  async savePassword() {
    const form = this.profile;
    form.error = "";
    if (form.new_password.length < 8) form.error = "Новый пароль — не короче 8 символов";
    else if (form.new_password !== form.again) form.error = "Новый пароль и подтверждение не совпадают";
    if (form.error) return;
    form.busy = true;
    try {
      await post("/api/auth/password", { current_password: form.current_password, new_password: form.new_password });
      form.open = false;
      toast("Пароль изменён. На других компьютерах потребовался бы новый вход.", "ok");
    } catch (error) {
      form.error = error.message;
    } finally {
      form.busy = false;
    }
  },
}));

window.Alpine = Alpine;                      // удобно для диагностики в консоли браузера
Alpine.start();
