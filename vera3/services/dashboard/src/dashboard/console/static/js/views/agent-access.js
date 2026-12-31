/** «Доступ агентов»: кто каким коннектором пользуется. Нажатие меняет одно право на сервере сразу. */
import { api } from "../api.js";
import { box, button, h, input, stamp, sub, toast } from "../kit.js";
import { patchChildren } from "../patch.js";
import { GROUPS, accessModel, accessOf, hasAccess, missing } from "./agent-access-model.js";
import { accessRow, confirmAll, pickList, stateTag, warnBroad } from "./agent-access-parts.js";
import { matrixGrid } from "./agent-access-matrix.js";
import { accessLog } from "./agent-access-log.js";
import { agentForm, rotateHubToken } from "./vera-hub-edit.js";
import { readShown } from "../visible.js";

const READ_MS = 15000, WRITE_MS = 25000;
const MODES = [["agents", "По агентам"], ["connectors", "По коннекторам"]];

export function agentAccessView(host, ctx, {matrix = false} = {}) {
  let model = null, mode = "agents", failed = "", notice = "", busy = false, reads = 0, wanted = null;
  const chosen = {agents:null, connectors:null};
  const search = input("", {type:"search", autocomplete:"off"});
  const connectorSearch = input("Коннектор", {type:"search",autocomplete:"off","aria-label":"Найти коннектор"});
  const modes = h("div", {class:"tabs", role:"group", "aria-label":"Как показать доступ"}, ...MODES.map(([id, text]) => {
    const tab = button(text, () => { mode = id; search.value = ""; notice = ""; paint(); });
    tab.dataset.mode = id;
    return tab;
  }));
  const list = h("nav", {class:"aa-list"});
  const detail = h("section", {class:"aa-detail", "aria-label":"Права"});
  const warning = h("p", {class:"note", role:"status", hidden:true});
  const log = accessLog();
  const root = matrix ? h("section", {class:"aa-page aa-embedded", "aria-label":"Доступы к коннекторам"},
    h("h2", {}, "Доступы к коннекторам"), box("aa-tools", search, connectorSearch,
      button("Обновить", () => reload(), "plain"), button("Добавить внешнего агента", () => agentForm(null, reload), "plain")),
    warning, detail, log.node)
    : h("div", {class:"page vera-page aa-page"}, h("h1", {}, "Доступ агентов"),
      sub("Переключатель сразу меняет право на сервере."), box("aa-tools", modes, search), warning,
      box("aa-columns", list, detail), log.node);

  const subject = () => model?.subjects.find(row => row.key === chosen.agents);
  const connector = () => model?.connectors.find(row => row.id === chosen.connectors);

  async function reload() {
    if (busy) return;
    const current = ++reads;
    const [hub, inner] = await Promise.allSettled([
      api.hubAccess(AbortSignal.timeout(READ_MS)), api.agentConnectors(AbortSignal.timeout(READ_MS))]);
    if (current !== reads) return;
    const ok = result => result.status === "fulfilled" ? result.value : null;
    const external=ok(hub), internal=ok(inner);
    const hubData=Array.isArray(external?.clients)&&Array.isArray(external?.categories)&&
      external.categories.every(group=>Array.isArray(group?.connectors))?external:null;
    const innerData=Array.isArray(internal?.subjects)&&Array.isArray(internal?.connectors)?internal:null;
    failed = [!hubData && "Внешние агенты не загрузились.", !innerData && "Агенты Веры не загрузились.",
      (!hubData || !innerData) && "Обновите раздел, чтобы повторить.",
      innerData?.unavailable?.length && "Список агентов SnifferBot сейчас недоступен."].filter(Boolean).join(" ");
    model = hubData || innerData ? accessModel(hubData,innerData) : null;
    if (wanted) aimAt(wanted);
    paint();
  }

  /** Любая запись идёт отсюда: сбой говорим словами и показываем то, что на сервере на самом деле. */
  async function write(send, done) {
    if (busy) return;
    busy = true;
    reads += 1;
    notice = "";
    paint();
    let fresh = null;
    try {
      fresh = await send();
      toast(done, "success");
    } catch (error) {
      notice = (error.status === 409 ? "Не сохранено. Права уже изменились, перечитываем." :
        error.status >= 400 && error.status < 500 ? "Не сохранено. Изменение не разрешено."
        : "Сервер не подтвердил изменение.");
    }
    busy = false;
    void log.refresh();
    if (fresh?.client && !wanted) {
      model.subjects = model.subjects.map(row => row.key === "client:" + fresh.client.id ? {...row, ...fresh.client} : row);
      paint();
    } else {
      // Должность меняет права всех своих инструментов, поэтому внутренних агентов читаем заново.
      await reload();
    }
  }

  function send(who, what, level) {
    const said = {none:"доступ закрыт", read:"доступ открыт", write:"чтение и запись открыты"}[level];
    return write(async () => {
      if (who.kind === "client") {
        const answer = await api.setHubAccess({client_id:who.id, connector_id:what.id, level, expected_rev:who.rev},
          AbortSignal.timeout(WRITE_MS));
        if (answer?.client?.id!==who.id || !Number.isSafeInteger(answer.client.rev) ||
            answer.client.access?.[what.id]?.level!==level) throw new Error("not confirmed");
        return answer;
      }
      const answer = await api.setAgentConnector({subject_id:who.id, connector_id:what.id, grant:level !== "none",
        expected_rev:who.rev}, AbortSignal.timeout(WRITE_MS));
      if (answer?.subject?.id!==who.id || !Number.isSafeInteger(answer.subject.rev) ||
          !Array.isArray(answer.subject.allow) || answer.subject.allow.includes(what.id)!==(level!=="none"))
        throw new Error("not confirmed");
      return null;
    }, `${who.label}, ${what.title}: ${said}`);
  }

  function set(who, what, level) {
    if (busy) return;
    const {via,change} = accessOf(model, who, what);
    if(!change)return;
    if (level === "none" && ["all", "project", "role"].includes(via)) warnBroad(who, what, via, () => send(who, what, level));
    else void send(who, what, level);
  }

  function pick(key) {
    chosen[mode] = key;
    notice = "";
    paint();
    // На узком экране список скрылся вместе с нажатой кнопкой: фокус переходит к выбранному.
    if (list.offsetParent === null) detail.querySelector("h2")?.focus();
    detail.querySelector(".aa-head")?.scrollIntoView({block:"nearest"});
  }

  function back() {
    const key = chosen[mode];
    chosen[mode] = null;
    paint();
    [...list.querySelectorAll("li")].find(row => row.dataset.key === key)?.querySelector("button").focus();
  }

  function head(title, ...rest) {
    return h("div", {class:"aa-head", "data-key":"head"},
      button(mode === "agents" ? "К списку агентов" : "К списку коннекторов", back, "plain aa-back"),
      h("h2", {tabIndex:-1}, title), ...rest,
      notice && h("p", {class:"note error", role:"alert"}, notice + " Ниже показано то, что действует сейчас."));
  }

  const row = (who, what, title, note) => accessRow({model, subject:who, connector:what, title, detail:note, busy, set});

  function clientTools(who) {
    const rows = missing(model, who);
    return box("toolbar",
      rows.length > 0 && button("Включить все нынешние", () => confirmAll(who, rows, () => write(
        () => api.grantAllHubAccess({client_id:who.id, expected_rev:who.rev}, AbortSignal.timeout(WRITE_MS)),
        `${who.label}: все нынешние включены`)), "plain"),
      button("Имя и включение", () => agentForm(who, reload), "plain"),
      button("Новый токен", () => rotateHubToken(who, reload), "plain"));
  }

  function agentDetail(who) {
    return [head(who.label, who.kind === "client" && !who.enabled && sub("Агент выключен: права сохранены, но подключиться он не может."),
      who.role && sub("Доступ получают все инструменты этой должности, кроме явных исключений."),
      who.kind === "client" && sub(who.last_seen_at ? "Последнее подключение " + stamp(who.last_seen_at) : "Ещё не подключался"),
      who.kind === "client" && clientTools(who)),
    ...model.subjects.filter(child => child.parent === who.id).map(child => h("details", {"data-key":child.key},
      h("summary", {}, child.label),
      child.connector_reader === false ? sub("Этот вызов не читает коннекторы.") :
        h("ul", {class:"bare"}, ...model.connectors.map(what => row(child, what, what.title, stateTag(what)))))),
    ...model.categories.filter(group => group.connectors.length).map(group => h("section", {"data-key":"group:" + group.id},
      h("h3", {}, group.title), h("ul", {class:"bare"}, ...group.connectors.map(what => row(who, what, what.title, stateTag(what))))))];
  }

  function connectorDetail(what) {
    const allowed = model.subjects.filter(who => hasAccess(model, who, what));
    return [head(what.title, sub(what.id), stateTag(what), what.error && sub(what.error),
      sub(allowed.length ? "Есть доступ: " + allowed.map(who => who.label).join(", ") : "Доступа нет ни у кого.")),
    ...GROUPS.map(([kind, title]) => [kind, title, model.subjects.filter(who => who.kind === kind && !who.parent)])
      .filter(([, , rows]) => rows.length).map(([kind, title, rows]) => h("section", {"data-key":"group:" + kind},
        h("h3", {}, title), h("ul", {class:"bare"}, ...rows.map(who => row(who, what, who.label,
          who.kind === "client" && !who.enabled && sub("Агент выключен"))))))];
  }

  function groups() {
    const match = text => text.toLocaleLowerCase("ru").includes(search.value.trim().toLocaleLowerCase("ru"));
    const total = model.connectors.length;
    const all = mode === "agents" ? GROUPS.map(([id, title]) => ({id, title, items:model.subjects
      .filter(who => who.kind === id && !who.parent && (match(who.label) || model.subjects.some(child => child.parent === who.id && match(child.label)))).map(who => ({key:who.key, label:who.label,
        note:`Коннекторов: ${model.connectors.filter(what => hasAccess(model, who, what)).length} из ${total}`}))}))
      : model.categories.map(({id, title, connectors}) => ({id, title, items:connectors.filter(what => match(what.title))
        .map(what => ({key:what.id, label:what.title,
          note:`Агентов с доступом: ${model.subjects.filter(who => hasAccess(model, who, what)).length}`}))}));
    return all.filter(group => group.items.length);
  }

  function paint() {
    if (matrix) {
      search.placeholder = "Найти агента";
      search.setAttribute("aria-label", "Найти агента");
      warning.textContent = [notice, failed].filter(Boolean).join(" ");
      warning.hidden = !warning.textContent;
      patchChildren(detail, model ? [matrixGrid(model,search.value,connectorSearch.value,busy,set,
        who=>ctx.open("agent-access",{key:who.key}))] : [failed ? button("Повторить",reload,"plain") : sub("Читаем права…")], true);
      return;
    }
    const agents = mode === "agents";
    for (const tab of modes.children) tab.setAttribute("aria-pressed", String(tab.dataset.mode === mode));
    search.placeholder = agents ? "Найти агента" : "Найти коннектор";
    search.setAttribute("aria-label", search.placeholder);
    list.setAttribute("aria-label", agents ? "Агенты" : "Коннекторы");
    const now = agents ? subject() : connector();
    // Выбранный пропал вместе с ответом сервера: сбой записи всё равно остаётся на виду.
    warning.textContent = [!now && notice, failed].filter(Boolean).join(" ");
    warning.hidden = !warning.textContent;
    root.dataset.chosen = String(Boolean(now));
    if (!model) {
      list.replaceChildren(failed ? button("Повторить", () => reload(), "plain", "refresh") : sub("Читаем права…"));
      detail.replaceChildren();
      return;
    }
    const found = groups();
    patchChildren(list, [...pickList(found, chosen[mode], pick),
      ...(found.length ? [] : [sub(search.value.trim() ? "Совпадений нет." : "Список пуст.")]),
      ...(agents ? [h("div", {"data-key":"add"}, button("Добавить внешнего агента",
        () => agentForm(null, name => aim({name})), "plain"))] : [])], true);
    patchChildren(detail, !now ? [sub(agents ? "Выберите агента, чтобы увидеть его коннекторы."
      : "Выберите коннектор, чтобы увидеть, у кого есть доступ.")] : agents ? agentDetail(now) : connectorDetail(now), true);
  }

  /** `client:7`, `tool:vera:…`, `connector:aib/broker` или имя только что созданного агента. */
  function aimAt({key, name}) {
    const id = key?.startsWith("connector:") && key.slice(10);
    if (id) [mode, chosen.connectors] = ["connectors", id];
    else {
      mode = "agents";
      chosen.agents = model?.subjects.find(row => row.key === key)?.parent ?? key ?? model?.subjects.find(row => row.kind === "client" && row.label === name)?.key ?? null;
    }
    wanted = null;
  }

  async function aim(params = {}) {
    wanted = params.key || params.name ? params : null;
    search.value = "";
    notice = "";
    await reload();
  }

  search.oninput = paint;
  connectorSearch.oninput = paint;
  host.replaceChildren(root);
  readShown(root, () => Promise.all([reload(), log.refresh()]), {topics:["hub"], every:300_000, fresh:true});
  paint();
  void aim(ctx.params ?? {});
  return {refresh:() => Promise.all([reload(), log.refresh()]), aim};
}
