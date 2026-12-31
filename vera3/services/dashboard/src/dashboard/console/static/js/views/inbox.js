/** Входящие Офиса на ресурсе `inbox` хранилища (docs/console-live-store.md). Поиск, фильтры
 * и раскрытые строки живут между обновлениями; сигнал потока правит только изменившиеся строки.
 * Фильтр сразу прячет уже загруженные строки, ответ сервера потом уточняет список. Пока список
 * прокручен вниз, новые строки сверху не вставляются, а копятся под кнопкой «Новых: N».
 * Экран открывается на сообщениях без решения; карточки Офиса живут на доске «Задачи».
 * Здесь только сборка частей; их обязанности описаны в docs/console-inbox-view.md. */
import { store } from "../store.js";
import { preparations } from "./inbox-questions.js";
import { recovery } from "./inbox-recovery.js";
import { rowActions } from "./inbox-actions.js";
import { drawing } from "./inbox-draw.js";
import { filterControls } from "./inbox-filters.js";
import { buildScreen } from "./inbox-parts.js";
import { reading } from "./inbox-read.js";
import { createState } from "./inbox-state.js";
import { visibleInbox } from "./inbox-visibility.js";
import { readShown } from "../visible.js";

export function inboxView(root, ctx) {
  const s = createState(ctx);
  const act = {};
  const n = buildScreen(root, ctx, s, act);
  const recoveryView = recovery(n.backlog, ctx);
  const pm = preparations(n.preparing);
  const filter = filterControls(s, n);
  const paint = drawing(root, s, n, filter, rowActions(root, s, ctx));
  const read = reading(s, n, filter, paint);
  Object.assign(act, {reset: filter.reset, selectSource: filter.selectSource, release: paint.release});

  void n.scope.refresh();
  const initial = filter.load();
  n.proposals.aim(ctx.params);
  const stops = [visibleInbox("inbox", root, read.show),
    readShown(root, pm.refresh, {topics: ["tasks", "inbox"], pause: 15_000}).stop,
    readShown(root, recoveryView.refresh, {topics: ["inbox"], pause: 15_000}).stop,
    readShown(root, n.proposals.refresh).stop];
  function dispose() {
    for (const stop of stops) stop();
    pm.destroy();
    clearTimeout(s.timer);
    recoveryView.destroy();
    n.proposals.destroy();
  }
  if (s.target) initial.then(() => { if (s.target) read.aim(ctx.params); });
  return {
    /** Фоновый сигнал обработало хранилище; явный вызов перечитывает страницу. */
    refresh: ({keepInput = false} = {}) => {
      if (keepInput) return Promise.resolve(true);
      void n.scope.refresh();
      void n.proposals.refresh();
      recoveryView.refresh();
      pm.refresh();
      return store.refresh("inbox");
    },
    aim: params => { n.proposals.aim(params); return read.aim(params); },
    dispose, destroy: dispose,
  };
}
