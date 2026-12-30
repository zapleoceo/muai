/** «Подключения»: серверы MCP, источники данных и журнал вызовов на одном экране. */
import { h } from "../dom.js";
import { connectorsView } from "./connectors.js";
import { hubLog } from "./hub-log.js";
import { hubServers } from "./hub-servers.js";
import { threadsPanel } from "./threads.js";

export function connectionsView(host, ctx) {
  const hub = hubServers(ctx), log = hubLog();
  const own = {hub, hublog:log};
  const target = Object.hasOwn(own, ctx.params?.key ?? "") ? own[ctx.params.key] : null;
  const head = h("h1", {}, "Коннекторы");
  const data = h("div", {});
  const top = h("div", {class:"connections-top"}, head, threadsPanel(), hub.node, log.node);
  host.replaceChildren(top, data);
  // Форма источника занимает весь экран: блоки хаба, как и «Сайты», на это время уходят со страницы.
  function editing(on) {
    if (on) top.remove();
    else if (!top.parentNode) {
      host.prepend(top);
      void hub.refresh({live:true});
    }
  }
  const sources = connectorsView(data, {...ctx, params:target ? {} : ctx.params, editing});
  // Список серверов приходит позже и сдвигает экран: переход по ссылке повторяем на готовом.
  hub.ready.then(() => { if (target) target.reveal(); else if (ctx.params?.key) sources.reveal(); });
  return {
    refresh(options) {
      void hub.refresh({live:Boolean(options?.keepInput)});
      if (!options?.keepInput) void log.refresh();
      return sources.refresh(options);
    },
    aim(params) {
      if (!Object.hasOwn(own, params.key ?? "")) return sources.aim(params);
      own[params.key].reveal();
    },
  };
}
