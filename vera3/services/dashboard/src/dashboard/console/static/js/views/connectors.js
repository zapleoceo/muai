/** Коннекторы Офиса. Только переход в существующую форму начинает вход. */
import { instagramSection } from "./connectorInstagram.js";
import { h } from "../dom.js";
import { duetWakeSection } from "./duetWake.js";
import { sitesSection } from "./sites.js";
import { note } from "./connectorCatalog.js";
import { revealConnector, renderConnectorList } from "./connectorList.js";
import { refreshConnectors } from "./connectorData.js";
import { connectorOwnerActions } from "./connectorOwnerActions.js";

export { connectorAlerts } from "./connectorData.js";

export function connectorsView(host, ctx) {
  const root = h("div", {});
  // Отдельно от списка: его фоновая перерисовка не должна сбивать ввод ключа и токена.
  const sites = sitesSection();
  const wake = h("div", {class:"connector-page"}, instagramSection(), duetWakeSection(), duetWakeSection(true));
  host.replaceChildren(root);
  const view = {
    key:ctx.params?.key, pending:null, confirming:null, busy:false, editing:null,
    rows:[], sequence:0, filter:"all", last:0, message:"", failure:false,
    render:() => renderConnectorList(view, host, root, ctx, sites, wake),
    reveal:() => revealConnector(view, root, sites),
    refresh:options => refreshConnectors(view, root, options),
  };
  Object.assign(view, connectorOwnerActions(view, root));
  root.replaceChildren(note("Проверяем подключения…"));
  view.refresh();
  return {
    reveal:view.reveal,
    refresh(options) {
      sites.refresh(options);
      return view.refresh(options);
    },
    aim(params) {
      view.key = params.key;
      view.pending = null;
      view.confirming = null;
      view.filter = "all";
      view.last = 0;
      return view.refresh();
    },
  };
}
