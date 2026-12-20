// Корпуса: справочник, состояние контроллеров, токены, порядок, диагностика.
import { post } from "../api.js";
import { app } from "../store.js";
import { confirmDialog, copyText, fmtAgo, fmtUptime, run, showDialog, toast } from "../ui.js";

function report(result, okText) {
  const names = (result && result.delivered || []).map((item) => item.name).join(", ");
  const offline = (result && result.offline || []).map((item) => item.name).join(", ");
  if (names) toast(`${okText}: ${names}` + (offline ? `. Офлайн: ${offline}` : ""), offline ? "warning" : "ok");
  else toast(`${okText} не выполнен: нет связи с корпусом`, "error");
}

export function buildingsPage() {
  return {
    token: { open: false, building: null, show: false, busy: false },
    busyId: null,
    _onSaved: null,
    _onTick: null,
    tick: 0,

    init() {
      this.$watch("token.open", (open) => showDialog(this.$refs.tokenDialog, open));
      this._onSaved = () => app.reloadBuildings();
      this._onTick = () => { this.tick += 1; };
      window.addEventListener("bell:building-saved", this._onSaved);
      this._timer = setInterval(this._onTick, 5000);
    },

    destroy() {
      clearInterval(this._timer);
      window.removeEventListener("bell:building-saved", this._onSaved);
    },

    get buildings() {
      return app.buildings;
    },
    get canManage() {
      return app.can("nodes.manage");
    },
    node(building) {
      return app.nodeFor(building.id);
    },
    ago(building) {
      this.tick;
      const node = this.node(building);
      if (!node || !node.last_seen) return null;
      return Math.max(0, (app.now() - Date.parse(node.last_seen)) / 1000);
    },
    agoText(building) {
      const node = this.node(building);
      if (node && node.online) return fmtAgo(this.ago(building));
      if (node && node.last_seen) return `был в сети ${fmtAgo(this.ago(building))}`;
      return "не выходил на связь";
    },
    uptime(building) {
      const node = this.node(building);
      return node && node.online ? fmtUptime(node.uptime) : "—";
    },
    playing(building) {
      const node = this.node(building);
      return { idle: "тишина", live: "живое вещание", jingle: "джингл", bell: "звонок", alarm: "тревога" }[node && node.playing] || "—";
    },

    edit(building) {
      window.dispatchEvent(new CustomEvent("bell:edit-building", { detail: building || null }));
    },
    async action(building, name, options = {}) {
      if (name === "restart") {
        const agreed = await confirmDialog({
          title: `Перезагрузить «${building.name}»?`,
          message: "Контроллер будет недоступен около минуты.", ok: "Перезагрузить", danger: true,
        });
        if (!agreed) return;
      }
      this.busyId = building.id;
      await run(async () => {
        const result = await post(`/api/buildings/${building.id}/${name}`, options);
        report(result, { test: "Пробный звонок отправлен", sync: "Расписание отправлено", restart: "Команда перезагрузки отправлена", relay: "Команда реле отправлена" }[name] || "Команда отправлена");
      });
      this.busyId = null;
    },
    async move(building, delta) {
      const ids = this.buildings.map((item) => item.id);
      const index = ids.indexOf(building.id);
      const target = index + delta;
      if (target < 0 || target >= ids.length) return;
      [ids[index], ids[target]] = [ids[target], ids[index]];
      await run(async () => {
        await post("/api/buildings/order", { ids });
        await app.reloadBuildings();
      });
    },

    // --- токен контроллера ---------------------------------------------------------------
    openToken(building) {
      this.token = { open: true, building, show: false, busy: false };
    },
    async regenerate() {
      const building = this.token.building;
      const agreed = await confirmDialog({
        title: "Перевыпустить токен?",
        message: "Старый токен перестанет работать сразу. Новый нужно вручную прописать в контроллере — иначе корпус потеряет связь с сервером.",
        ok: "Перевыпустить", danger: true,
      });
      if (!agreed) return;
      this.token.busy = true;
      await run(async () => {
        this.token.building = await post(`/api/buildings/${building.id}/token`);
        this.token.show = true;
        toast("Токен перевыпущен", "ok");
      });
      this.token.busy = false;
    },
    copyToken() {
      copyText(this.token.building.token);
    },
  };
}
