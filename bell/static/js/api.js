// Единая точка обращения к REST API панели.
// Все ошибки сервера приходят в виде {"detail": {"code", "message", ...}} — здесь они превращаются в ApiError.

export class ApiError extends Error {
  constructor(status, code, message, extra = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    Object.assign(this, extra);
  }
}

const PHRASES = {
  401: "Требуется вход в систему",
  403: "Недостаточно прав для этого действия",
  404: "Не найдено",
  409: "Конфликт: данные уже изменились",
  413: "Файл слишком большой",
  503: "Сервис временно недоступен",
};

function describe(status, data) {
  const detail = data ? data.detail : null;
  if (typeof detail === "string" && detail.trim()) return { code: "error", message: detail };
  if (Array.isArray(detail) && detail.length) {
    return { code: "validation", message: String(detail[0].msg || "Проверьте правильность заполнения формы") };
  }
  if (detail && typeof detail === "object" && detail.message) return detail;
  return {
    code: "error",
    message: PHRASES[status] || (status >= 500 ? "Внутренняя ошибка сервера" : "Запрос не выполнен"),
  };
}

async function readJson(response) {
  try {
    if (/json/i.test(response.headers.get("content-type") || "")) return await response.json();
  } catch (error) {
    /* ответ оборвался — ошибку покажет статус */
  }
  return null;
}

export async function request(method, path, body, { signal } = {}) {
  const init = { method, credentials: "same-origin", headers: { Accept: "application/json" }, signal };
  if (body instanceof FormData) init.body = body;
  else if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (error) {
    if (error && error.name === "AbortError") throw error;
    throw new ApiError(0, "network", "Сервер не отвечает. Проверьте подключение к школьной сети.");
  }
  const data = await readJson(response);
  if (!response.ok) {
    const info = describe(response.status, data);
    if (response.status === 401) window.dispatchEvent(new CustomEvent("bell:unauthorized"));
    throw new ApiError(response.status, info.code, info.message, info);
  }
  return data;
}

export const get = (path, options) => request("GET", path, undefined, options);
export const post = (path, body, options) => request("POST", path, body ?? {}, options);
export const put = (path, body, options) => request("PUT", path, body ?? {}, options);
export const del = (path, body, options) => request("DELETE", path, body, options);

/** Скачивание файла с теми же проверками, что и у JSON-запросов. */
export async function fetchBlob(path) {
  let response;
  try {
    response = await fetch(path, { credentials: "same-origin" });
  } catch (error) {
    throw new ApiError(0, "network", "Сервер не отвечает. Проверьте подключение к школьной сети.");
  }
  if (!response.ok) {
    const info = describe(response.status, await readJson(response));
    throw new ApiError(response.status, info.code, info.message, info);
  }
  const name = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(response.headers.get("content-disposition") || "")?.[1];
  return { blob: await response.blob(), name: name ? decodeURIComponent(name) : "download" };
}

export function saveBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const link = Object.assign(document.createElement("a"), { href: url, download: name });
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}
