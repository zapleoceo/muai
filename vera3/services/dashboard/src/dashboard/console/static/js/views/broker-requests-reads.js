// Экран «Запросы» Брокера: чтение списка, очереди и открытой записи. Правила — console-broker-requests.md.
import { api, button, errorPanel, number, sub } from "../kit.js";
import { staleText } from "../stale.js";
import { requestSettled } from "./broker-request-state.js";
import { detailsView } from "./broker-requests-details.js";

const path = "studio/broker/requests";
export const zone = new Intl.DateTimeFormat().resolvedOptions().timeZone;
export const interval = 5_000;

/**
 * Чтения экрана. `s` — состояние экрана из `broker-requests.js`, `ui` — узлы экрана;
 * `rows`, `turn`, `apply` — действия экрана (таблица, страница, фильтры).
 */
export function requestReads(s, { out, details, queue, form, utc, notice, paging, emptyRow }, { rows, turn, apply }) {
  function params() {
    const result = new URLSearchParams(s.query);
    result.set("sort", s.sort);
    result.set("dir", s.dir);
    if (s.filterZone) result.set("tz", s.filterZone);
    out.href = "api/" + path + ".csv?" + result;
    if (s.page) result.set("page", s.page);
    return result;
  }

  // Без force — чтение по таймеру: пропускается, пока идёт прежнее, и у завершённой записи.
  async function refreshDetails(force = false) {
    if (!s.selected || (!force && (s.detailLoading || s.settled))) return;
    const ticket = ++s.detailSeq;
    s.detailLoading = true;
    try {
      const data = await api(path + "/" + encodeURIComponent(s.selected));
      if (ticket !== s.detailSeq) return;
      s.settled = requestSettled(data);
      const signature = JSON.stringify(data);
      if (signature !== s.selectedData) {
        details.replaceChildren(...detailsView(data));
        s.selectedData = signature;
      }
    } catch (err) {
      if (ticket === s.detailSeq && !s.selectedData) details.replaceChildren(errorPanel(err, () => refreshDetails(true)));
    } finally {
      if (ticket === s.detailSeq) s.detailLoading = false;
    }
  }

  async function refreshQueue() {
    if (Date.now() - s.queueAt < 15_000) return;
    s.queueAt = Date.now();
    const ticket = ++s.queueSeq;
    try {
      const data = await api(path + "/queue");
      if (ticket !== s.queueSeq) return;
      if ("stale" in queue.dataset) { delete queue.dataset.stale; queue.replaceChildren(); }
      for (const [status, name] of [["pending", "В очереди"], ["running", "В работе"]]) {
        let control = queue.querySelector('[data-queue="' + status + '"]');
        if (!control) {
          control = button("", () => {
            form.reset();
            s.filterZone = zone;
            utc.hidden = true;
            form.elements.namedItem("status").value = status;
            s.sort = "time";
            s.dir = "desc";
            apply();
          }, "plain");
          control.dataset.queue = status;
          queue.append(control);
        }
        control.textContent = name + " · " + number(data.by_status?.[status] ?? 0);
      }
    } catch {
      if (ticket !== s.queueSeq) return;
      // Очередь восстанавливается отдельно от списка запросов.
      queue.dataset.stale = "";
      queue.replaceChildren(sub("Очередь не ответила"));
    }
  }

  // force — действие владельца (кнопка, фильтры, сортировка, страница, «Обновить раздел»); без force — таймер.
  async function refresh(force = false) {
    void refreshDetails(force);
    void refreshQueue();
    if (s.loading && !force) return;
    const cadence = s.page === 0 && s.sort === "time" && s.dir === "desc" ? interval : 20_000;
    if (!force && Date.now() - s.listedAt < cadence) return;
    const ticket = ++s.seq;
    s.loading = true;
    s.listedAt = Date.now();
    if (!s.items.length && force) { notice.hidden = false; notice.textContent = "Загрузка…"; }
    try {
      const data = await api(path + "?" + params());
      if (ticket !== s.seq) return;
      s.items = data.items;
      s.readAt = Date.now();
      rows();
      recheckSelected();
      emptyRow.hidden = !!s.items.length;
      notice.hidden = true;
      const signature = String(s.page) + ":" + String(data.next_page);
      if (paging.dataset.page !== signature) {
        paging.dataset.page = signature;
        paging.replaceChildren(
          s.page ? button("С начала", () => turn(0), "plain") : "",
          s.page ? button("Предыдущая страница", () => turn(s.page - 1), "plain") : "",
          data.next_page != null ? button("Следующая страница", () => turn(data.next_page), "plain") : "");
      }
    } catch (err) {
      if (ticket === s.seq) {
        notice.textContent = s.readAt ? staleText(s.readAt) + " " + err.message : err.message;
        notice.hidden = false;
      }
    } finally {
      if (ticket === s.seq) s.loading = false;
    }
  }

  // Строка завершённой записи в свежем списке изменилась — карточку перечитываем один раз.
  function recheckSelected() {
    const row = s.selected && s.items.find(item => item.ref === s.selected);
    if (!row) return;
    const signature = JSON.stringify(row);
    if (signature === s.selectedRow) return;
    s.selectedRow = signature;
    if (s.settled) void refreshDetails(true);
  }

  return { refresh, refreshDetails };
}
