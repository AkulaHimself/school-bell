// Утилиты интерфейса: всплывающие уведомления, диалог подтверждения, волны нажатия, форматирование.
import Alpine from "../vendor/alpine.min.js";
import { fetchBlob, saveBlob } from "./api.js";

export const ui = Alpine.reactive({ toasts: [], confirmState: null, busy: 0 });
Alpine.store("ui", ui);

let toastSeq = 0;

/** Короткое сообщение внизу экрана. type: info | ok | error | warning. */
export function toast(message, options = {}) {
  const settings = typeof options === "string" ? { type: options } : options;
  const id = ++toastSeq;
  ui.toasts.push({
    id, message,
    type: settings.type || "info",
    action: settings.action || null,
  });
  const timeout = settings.timeout === undefined ? 5000 : settings.timeout;
  if (timeout > 0) setTimeout(() => dismissToast(id), timeout);
  return id;
}

export function dismissToast(id) {
  const index = ui.toasts.findIndex((item) => item.id === id);
  if (index >= 0) ui.toasts.splice(index, 1);
}

window.addEventListener("bell:toast", (event) => toast(event.detail.message, event.detail));

/** Диалог подтверждения: await confirmDialog({...}) → true/false. */
export function confirmDialog({ title, message, ok = "Подтвердить", cancel = "Отмена", danger = false }) {
  return new Promise((resolve) => {
    ui.confirmState = { title, message, ok, cancel, danger, resolve };
  });
}

/** Открывает/закрывает <dialog> по флагу состояния компонента. */
export function showDialog(element, open = true) {
  if (!element) return;
  if (open && !element.open) element.showModal();
  else if (!open && element.open) element.close();
}

export function closeDialog(element) {
  if (element && element.open) element.close();
}

export function settleConfirm(result) {
  const state = ui.confirmState;
  if (!state) return;
  ui.confirmState = null;
  state.resolve(result);
}

/** Запускает действие с уведомлением об ошибке; okMessage может быть строкой или функцией от результата. */
export async function run(action, okMessage = null) {
  ui.busy += 1;
  try {
    const result = await action();
    if (okMessage) {
      const text = typeof okMessage === "function" ? okMessage(result) : okMessage;
      if (text) toast(text, "ok");
    }
    return result;
  } catch (error) {
    if (error && error.name === "AbortError") return undefined;
    toast(errorMessage(error), "error");
    return undefined;
  } finally {
    ui.busy -= 1;
  }
}

export function errorMessage(error) {
  if (!error) return "Неизвестная ошибка";
  if (error.status === 403 && error.permission) {
    const titles = window.PERMISSION_TITLES || {};
    return `Нужно право «${titles[error.permission] || error.permission}»`;
  }
  return error.message || String(error);
}

// --- волны нажатия (state layer по MD3) -----------------------------------------
document.addEventListener("pointerdown", (event) => {
  const host = event.target instanceof Element ? event.target.closest(".btn, .icon-btn, .fab, .chip, .nav-item, .preset") : null;
  if (!host || host.disabled || event.button !== 0) return;
  const rect = host.getBoundingClientRect();
  if (!rect.width) return;
  const size = Math.max(rect.width, rect.height) * 1.15;
  const ripple = document.createElement("span");
  ripple.className = "ripple";
  ripple.style.width = ripple.style.height = `${size}px`;
  ripple.style.left = `${event.clientX - rect.left - size / 2}px`;
  ripple.style.top = `${event.clientY - rect.top - size / 2}px`;
  host.appendChild(ripple);
  setTimeout(() => ripple.remove(), 650);
});

// --- форматирование ----------------------------------------------------------------
const MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const MONTHS_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
export const WEEKDAYS_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
export const WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"];
const DAY_MS = 86_400_000;

const pad = (value, size = 2) => String(value).padStart(size, "0");

/** plural(3, ["день", "дня", "дней"]) → «дня». */
export function plural(count, forms) {
  const absolute = Math.abs(count) % 100;
  const last = absolute % 10;
  if (absolute > 10 && absolute < 20) return forms[2];
  if (last === 1) return forms[0];
  if (last >= 2 && last <= 4) return forms[1];
  return forms[2];
}

export function fmtAgo(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 5) return "только что";
  if (seconds < 60) return `${Math.round(seconds)} с назад`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} мин назад`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} ч назад`;
  return `${Math.round(seconds / 86400)} дн. назад`;
}

export function fmtUptime(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds % 86400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  if (days) return `${days} ${plural(days, ["день", "дня", "дней"])} ${hours} ч`;
  if (hours) return `${hours} ч ${minutes} мин`;
  if (minutes) return `${minutes} мин`;
  return `${seconds} с`;
}

/** 95 → «1:35», 3723 → «1:02:03». */
export function fmtDuration(seconds) {
  const total = Math.max(0, Math.round(seconds || 0));
  const h = Math.floor(total / 3600);
  const m = Math.floor(total % 3600 / 60);
  const s = total % 60;
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

export function fmtBytes(value) {
  if (value === null || value === undefined) return "—";
  const units = ["Б", "КБ", "МБ", "ГБ"];
  let index = 0;
  let number = Number(value);
  while (number >= 1024 && index < units.length - 1) {
    number /= 1024;
    index += 1;
  }
  return `${index ? number.toFixed(number >= 10 ? 0 : 1).replace(".", ",") : number} ${units[index]}`;
}

export function fmtDate(value) {
  const date = value instanceof Date ? value : new Date(typeof value === "string" && value.length === 10 ? `${value}T00:00:00` : value);
  return Number.isNaN(date.getTime()) ? "—" : `${pad(date.getDate())}.${pad(date.getMonth() + 1)}.${date.getFullYear()}`;
}

export function fmtTime(value, withSeconds = false) {
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return withSeconds ? `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}` : `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function fmtDateTime(value) {
  return value ? `${fmtDate(value)} ${fmtTime(value, true)}` : "—";
}

export function fmtDateLong(value) {
  const date = value instanceof Date ? value : new Date(`${value}T00:00:00`);
  if (Number.isNaN(date.getTime())) return "—";
  return `${date.getDate()} ${MONTHS_GEN[date.getMonth()]} ${date.getFullYear()}`;
}

export function monthName(year, month) {
  return `${MONTHS_NOM[month]} ${year}`;
}

export function weekdayName(index) {
  return WEEKDAYS[index] || "";
}

/** Секунды с полуночи → «ЧЧ:ММ:СС». */
export function hms(seconds) {
  const total = ((Math.round(seconds || 0) % 86400) + 86400) % 86400;
  return `${pad(Math.floor(total / 3600))}:${pad(Math.floor(total % 3600 / 60))}:${pad(total % 60)}`;
}

/** «ЧЧ:ММ», «ЧЧ:ММ:СС» или «Ч» → секунды с полуночи; null, если не похоже на время. */
export function parseClock(text) {
  const match = /^(\d{1,2}):?(\d{2})?(?::(\d{2}))?$/.exec(String(text ?? "").trim());
  if (!match) return null;
  const hours = Number(match[1]);
  const minutes = Number(match[2] || 0);
  const seconds = Number(match[3] || 0);
  if (hours > 23 || minutes > 59 || seconds > 59) return null;
  return hours * 3600 + minutes * 60 + seconds;
}

/** «YYYY-MM-DD» локальной даты. */
export function isoDate(date) {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

export function parseIsoDate(text) {
  const [year, month, day] = String(text).split("-").map(Number);
  return new Date(year, month - 1, day);
}

/** Значение для <input type="datetime-local"> по местному времени. */
export function localInput(date) {
  return `${isoDate(date)}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function debounce(fn, delay = 250) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), delay);
  };
}

export function initials(name) {
  return String(name || "?").trim().split(/\s+/).slice(0, 2).map((part) => part[0]).join("").toUpperCase() || "?";
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("Скопировано в буфер обмена", "ok");
  } catch (error) {
    toast("Не удалось скопировать — выделите текст вручную", "warning");
  }
}

export async function download(path, fallbackName = "download") {
  try {
    const { blob, name } = await fetchBlob(path);
    saveBlob(blob, name || fallbackName);
  } catch (error) {
    toast(errorMessage(error), "error");
  }
}

export function debounceTicks(fn) {
  let frame = 0;
  return () => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(fn);
  };
}
