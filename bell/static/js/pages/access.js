// Доступ: учётные записи и роли с матрицей прав.
import { del, get, post, put } from "../api.js";
import { app } from "../store.js";
import { confirmDialog, fmtDateTime, initials, run, showDialog, toast } from "../ui.js";

export function accessPage() {
  return {
    tab: "users",
    users: [],
    roles: [],
    permissions: {},
    user: { open: false, busy: false, error: "", id: null, username: "", full_name: "", role_id: "", password: "", enabled: true },
    role: { open: false, busy: false, error: "", id: null, key: "", name: "", description: "", permissions: [], system: false, admin: false },

    async init() {
      this.permissions = (app.meta && app.meta.permissions) || {};
      await this.load();
      this.$watch("user.open", (open) => showDialog(this.$refs.userDialog, open));
      this.$watch("role.open", (open) => showDialog(this.$refs.roleDialog, open));
    },

    async load() {
      [this.users, this.roles] = await Promise.all([get("/api/users"), get("/api/roles")]);
    },

    /** Действие формы: ошибка показывается в диалоге, а не всплывашкой. */
    async attempt(form, action) {
      form.busy = true;
      form.error = "";
      try {
        await action();
      } catch (error) {
        form.error = error.message;
      } finally {
        form.busy = false;
      }
    },

    // --- права по разделам -----------------------------------------------------------------
    get sections() {
      const order = [];
      const byTitle = {};
      for (const [key, info] of Object.entries(this.permissions)) {
        if (!byTitle[info.section]) {
          byTitle[info.section] = { title: info.section, items: [] };
          order.push(byTitle[info.section]);
        }
        byTitle[info.section].items.push({ key, title: info.title });
      }
      return order;
    },
    hasPermission(key) {
      return this.role.permissions.includes("*") || this.role.permissions.includes(key);
    },
    sectionState(section) {
      const total = section.items.length;
      const checked = section.items.filter((item) => this.hasPermission(item.key)).length;
      return checked === 0 ? "none" : checked === total ? "all" : "some";
    },
    togglePermission(key) {
      if (this.role.admin) return;
      const list = this.role.permissions;
      const index = list.indexOf(key);
      if (index >= 0) list.splice(index, 1); else list.push(key);
    },
    toggleSection(section) {
      if (this.role.admin) return;
      const keys = section.items.map((item) => item.key);
      const rest = this.role.permissions.filter((key) => !keys.includes(key));
      this.role.permissions = this.sectionState(section) === "all" ? rest : [...rest, ...keys];
    },
    roleTitle(id) {
      const role = this.roles.find((item) => item.id === id);
      return role ? role.name : "—";
    },
    initials(name) {
      return initials(name);
    },
    usersText(count) {
      return `${count} ${count === 1 ? "пользователь" : count > 1 && count < 5 ? "пользователя" : "пользователей"}`;
    },
    lastLogin(user) {
      return user.last_login_at ? fmtDateTime(user.last_login_at) : "ещё не входил";
    },
    summary(role) {
      if (role.permissions.includes("*")) return "Все права";
      const known = role.permissions.filter((key) => this.permissions[key]);
      if (!known.length) return "Без прав";
      const sections = [...new Set(known.map((key) => this.permissions[key].section))];
      return sections.join(", ");
    },

    // --- пользователи ----------------------------------------------------------------------
    openUser(user) {
      const fallback = this.roles.find((role) => role.key === "duty") || this.roles[0];
      this.user = {
        open: true, busy: false, error: "", password: "",
        id: user ? user.id : null,
        username: user ? user.username : "",
        full_name: user ? user.full_name : "",
        role_id: String(user ? user.role_id : (fallback ? fallback.id : "")),
        enabled: user ? user.enabled : true,
      };
    },
    async saveUser() {
      const form = this.user;
      if (!form.password && !form.id) {
        form.error = "Придумайте пароль";
        return;
      }
      const body = {
        username: form.username.trim(),
        full_name: form.full_name.trim(),
        role_id: Number(form.role_id),
        enabled: form.enabled,
        password: form.password || null,
      };
      await this.attempt(form, async () => {
        if (form.id) await put(`/api/users/${form.id}`, body);
        else await post("/api/users", body);
        toast(form.id ? "Учётная запись изменена" : "Учётная запись создана", "ok");
        form.open = false;
        await this.load();
      });
    },
    async toggleUser(user) {
      await run(async () => {
        await put(`/api/users/${user.id}`, {
          username: user.username, full_name: user.full_name, role_id: user.role_id, enabled: !user.enabled, password: null,
        });
        toast(user.enabled ? `Учётная запись «${user.username}» заблокирована` : `Учётная запись «${user.username}» разблокирована`, "ok");
        await this.load();
      });
    },
    async removeUser(user) {
      const agreed = await confirmDialog({
        title: `Удалить учётную запись «${user.username}»?`,
        message: "Пользователь потеряет доступ к панели. Действие нельзя отменить.", ok: "Удалить", danger: true,
      });
      if (!agreed) return;
      await run(async () => {
        await del(`/api/users/${user.id}`);
        toast("Учётная запись удалена", "ok");
        await this.load();
      });
    },

    // --- роли ------------------------------------------------------------------------------
    openRole(role) {
      this.role = {
        open: true, busy: false, error: "",
        id: role ? role.id : null,
        key: role ? role.key : "",
        name: role ? role.name : "",
        description: role ? role.description : "",
        permissions: role ? [...role.permissions] : [],
        system: role ? role.system : false,
        admin: !!role && role.key === "admin",
      };
    },
    async saveRole() {
      const form = this.role;
      if (!form.key.trim() || !form.name.trim()) {
        form.error = "Заполните ключ и название роли";
        return;
      }
      const body = {
        key: form.key.trim(), name: form.name.trim(), description: form.description.trim(),
        permissions: form.admin ? ["*"] : [...form.permissions],
      };
      await this.attempt(form, async () => {
        if (form.id) await put(`/api/roles/${form.id}`, body);
        else await post("/api/roles", body);
        toast(form.id ? "Роль изменена — права применяются сразу" : "Роль создана", "ok");
        form.open = false;
        await this.load();
      });
    },
    async removeRole(role) {
      const agreed = await confirmDialog({
        title: `Удалить роль «${role.name}»?`,
        message: "Роль можно удалить, только если с ней не осталось пользователей.", ok: "Удалить", danger: true,
      });
      if (!agreed) return;
      await run(async () => {
        await del(`/api/roles/${role.id}`);
        toast("Роль удалена", "ok");
        await this.load();
      });
    },
  };
}
