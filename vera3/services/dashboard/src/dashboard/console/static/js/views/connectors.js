/** Аккаунты источников: чтение состояния, строки и карточки. Только переход в форму начинает вход. */
import { api } from "../api.js";
import { connectorLabel } from "../connector-states.js";
import { errorPanel, fill, stamp } from "../kit.js";
import { preserve } from "../preserve.js";
import { plural } from "../ui.js";
import { connectorDetails, loginLink, PURPOSE, statusOf } from "./connectorCard.js";
import { connectorOwnerActions } from "./connectorOwnerActions.js";
import { PERSONAL_ZALO } from "./connectorZaloPersonal.js";

const rowKey = s => s.id ? s.key + "-" + s.id : s.key;
const TITLES = {zalo:"Zalo OA", [PERSONAL_ZALO]:"Личный Zalo"};
const SILENT = ["new", "inactive", "connected", "online", "partial"];

function essence(s) {
  if (s.delivery_error || s.accounts?.some(account => account.delivery_error)) return "Доставка задерживается";
  if (s.key === "zalo" && statusOf(s) === "ok" && s.last_seen) return "Проверен " + stamp(s.last_seen);
  if (!SILENT.includes(s.state)) return connectorLabel(s.state);
  const [all, words] = s.mailboxes ? [s.mailboxes, ["ящик", "ящика", "ящиков"]] : [s.accounts ?? [], ["аккаунт", "аккаунта", "аккаунтов"]];
  if (s.state === "partial") return s.usable + " из " + s.active + " " + plural(s.active, words[0] + "а", words[2], words[2]);
  if (all.length && s.state === "connected") return all.length + " " + plural(all.length, ...words);
  return PURPOSE[s.key];
}

export function connectorSources(page, list) {
  const view = {
    rows:[], editing:null, pending:null, confirming:null, busy:false, message:"", failed:false, last:0, sequence:0,
    body:() => page.body(view), render:() => page.paint(view), open:page.open, retarget:page.retarget, refresh,
    /** Карточку открыли заново: набранное для устройства возвращаем, вход с кодом или ключом начинается сначала. */
    reset(key) {
      const {form, key:owner} = view.editing ?? {};
      if (owner !== key || !form?.matches("[data-draft]")) view.editing = null;
      view.confirming = null;
      view.message = "";
    },
  };
  Object.assign(view, connectorOwnerActions(view));

  async function refresh({keepInput = false, check, keepMessage = false} = {}) {
    const body = view.body();
    if (view.busy || (view.editing && body)) return;
    if (keepInput && (Date.now() - view.last < 30000
      || (body && (body.querySelector("details[open]") || view.confirming || view.pending)))) return;
    const current = ++view.sequence;
    view.confirming = null;
    if (!keepMessage) view.message = "";
    list.setAttribute("aria-busy", "true");
    try {
      const rows = (await api.connectors()).filter(s => PURPOSE[s.key]);
      if (current !== view.sequence) return;
      view.rows = rows;
      view.last = Date.now();
      view.failed = false;
      const key = check || view.pending, s = key && rows.find(row => rowKey(row) === key);
      if (s) view.message = (TITLES[key] || s.title) + " · " + connectorLabel(s.state) + "." +
        (view.pending ? " Сверьте результат входа в открытой вкладке." : "");
      view.pending = null;
    } catch {
      if (current !== view.sequence) return;
      view.rows = [];
      view.failed = true;
    } finally {
      if (current === view.sequence) {
        list.removeAttribute("aria-busy");
        view.render();
      }
    }
  }

  const items = () => view.rows.map(s => {
    const key = rowKey(s), status = statusOf(s), title = TITLES[s.key] || s.title;
    return {key, art:s.key, title, status, sub:essence(s), owner:view,
      action:status === "login" && loginLink(s, view, title),
      draw(body, server) {
        // Открытую форму не пересобираем: в ней набранное.
        if (!view.editing) return preserve(body, () => fill(body, ...connectorDetails(s, view, server)));
        if (!view.editing.form.isConnected) body.replaceChildren(view.editing.form);
      }};
  });
  return {items, refresh,
    failure:() => view.failed ? [errorPanel(new Error("Не удалось проверить подключения."), () => refresh())] : []};
}
