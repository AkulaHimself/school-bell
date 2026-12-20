// Вход в панель и мастер первичной настройки.
import { post } from "../api.js";
import { app } from "../store.js";

export function loginPage() {
  return {
    username: "",
    password: "",
    busy: false,
    error: "",
    show: false,

    async submit() {
      if (this.busy) return;
      this.busy = true;
      this.error = "";
      try {
        await app.login(this.username.trim(), this.password);
      } catch (error) {
        this.error = error.status === 429
          ? `${error.message} Повторить можно через ${Math.ceil(error.retry_after || 60)} с.`
          : error.message;
      } finally {
        this.busy = false;
      }
    },
  };
}

export function setupPage() {
  return {
    step: 1,
    busy: false,
    error: "",
    timezones: ["Europe/Kaliningrad", "Europe/Moscow", "Europe/Volgograd", "Europe/Saratov", "Europe/Astrakhan",
      "Europe/Samara", "Asia/Yekaterinburg", "Asia/Omsk", "Asia/Novosibirsk", "Asia/Barnaul", "Asia/Tomsk",
      "Asia/Krasnoyarsk", "Asia/Irkutsk", "Asia/Chita", "Asia/Yakutsk", "Asia/Vladivostok", "Asia/Magadan",
      "Asia/Sakhalin", "Asia/Kamchatka", "Europe/Minsk", "Europe/Kiev", "Asia/Almaty", "Asia/Tashkent", "Asia/Bishkek",
      "Asia/Baku", "Asia/Yerevan", "Asia/Tbilisi"],
    form: {
      school_name: "Школа",
      timezone: "Europe/Moscow",
      username: "admin",
      password: "",
      again: "",
      full_name: "Администратор",
      buildings_count: 5,
      ip_start: "",
    },

    get stepValid() {
      if (this.step === 1) return this.form.school_name.trim().length > 0;
      if (this.step === 2) {
        return this.form.username.trim().length >= 3 && this.form.password.length >= 8 && this.form.password === this.form.again;
      }
      return this.form.buildings_count >= 1 && this.form.buildings_count <= 50;
    },
    get hint() {
      if (this.step !== 2) return "";
      if (this.form.password && this.form.password.length < 8) return "Пароль — не короче 8 символов";
      if (this.form.again && this.form.password !== this.form.again) return "Пароли не совпадают";
      return "";
    },

    next() {
      if (!this.stepValid || this.busy) return;
      if (this.step < 3) {
        this.step += 1;
        return;
      }
      this.submit();
    },
    back() {
      if (this.step > 1) this.step -= 1;
    },

    async submit() {
      this.busy = true;
      this.error = "";
      const { again, ...form } = this.form;
      try {
        await post("/api/setup", {
          ...form,
          school_name: form.school_name.trim(),
          username: form.username.trim(),
          ip_start: form.ip_start.trim() || null,
        });
        await app.login(form.username.trim(), form.password);
      } catch (error) {
        this.error = error.message;
      } finally {
        this.busy = false;
      }
    },
  };
}
