/** «Дубли»: пары карточек по одной. «Один человек» объединяет с предпросмотром, «Разные» запоминает отказ. */
import { api, box, button, form, h, modal, stamp, sub, toast } from "../kit.js";
import { finished } from "./vera-merge.js";

const KINDS = { suggestion: "Предложение Веры", username: "Одинаковый @username", email: "Одинаковый рабочий email" };
const COUNT_NAMES = { relationships: "связей", aliases: "идентификаторов", events: "событий", suggestions: "предложений" };

const personBox = (p, badge, dossier) => box("stack",
  sub(badge), h("h3", {}, p.name), sub([p.type, p.username && "@" + p.username, `№${p.id}`].filter(Boolean).join(" · ")),
  dossier && sub(`${dossier.msg_count ?? 0} сообщений${dossier.dom_project ? ` · ${dossier.dom_project}` : ""}`),
  ...(dossier?.samples ?? []).slice(0, 2).map((text) => sub(`«${text}»`)));

export function dupesView(root) {
  const stage = box("stack");
  const head = h("p", { class: "muted", role: "status" });
  let items = [];
  let at = 0;
  let keep = null;
  let busy = false;
  let listRequest = 0;
  let pairRequest = 0;

  async function show() {
    const request = ++pairRequest;
    if (items.length === 0) {
      stage.replaceChildren(box("empty", "Предложений на проверку нет. Остальных людей объединяйте из карточки в «Людях»."));
      head.textContent = "Очередь пуста";
      return;
    }
    at = Math.min(at, items.length - 1);
    const item = items[at];
    head.textContent = `${at + 1} из ${items.length} · ${KINDS[item.kind] ?? item.reason}${item.confidence ? ` · уверенность ${Math.round(item.confidence * 100)}%` : ""}`;
    stage.replaceChildren(h("p", { class: "muted" }, "Загрузка пары…"));
    try {
      const params = new URLSearchParams({ a: item.a, b: item.b });
      if (keep) params.set("keep", String(keep));
      const pair = await api(`vera/duplicates/pair?${params}`);
      if (request !== pairRequest) return;
      keep = pair.keep;
      const [first, second] = pair.people;
      const stay = pair.keep === first.id ? first : second;
      const drop = stay === first ? second : first;
      const body = { a: item.a, b: item.b, keep: stay.id, ...(item.suggestion_id ? { suggestion_id: item.suggestion_id } : {}) };
      const act = (path, text) => async () => {
        if (busy) return;
        busy = true;
        try {
          const result = await api(`vera/duplicates/${path}`, body);
          keep = null;
          if (path === "merge") finished(text, result.audit_ids, () => {});
          else toast(text);
          await load();
        } catch (error) { toast(error.message); } finally { busy = false; }
      };
      stage.replaceChildren(
        box("vera-split", personBox(stay, "останется главной", pair.dossiers[stay.id]), personBox(drop, "вольётся", pair.dossiers[drop.id])),
        sub(`Переедет: ${Object.entries(pair.counts ?? {}).filter(([k]) => COUNT_NAMES[k]).map(([k, v]) => `${COUNT_NAMES[k]} ${v}`).join(", ") || "ничего, кроме карточки"}`),
        ...pair.blockers.map((b) => h("p", { class: "error" }, String(b))),
        pair.would_be_refused && h("p", { class: "error", role: "alert" }, "Защита не позволит объединить: нужен ручной разбор."),
        box("toolbar",
          button("Это один человек", act("merge", "Карточки объединены"), "primary"),
          button("Разные люди", act("reject", "Запомнил: это разные люди"), "plain"),
          button("Поменять местами", () => { keep = drop.id; show(); }, "plain"),
          button("Пропустить", () => { at = (at + 1) % items.length; keep = null; show(); }, "plain")));
      if (pair.would_be_refused) stage.querySelector("button.primary").disabled = true;
    } catch (error) {
      if (request !== pairRequest) return;
      stage.replaceChildren(h("p", { class: "error", role: "alert" }, error.message),
        items.length > 1 ? button("Следующая пара", () => { at = (at + 1) % items.length; keep = null; show(); }, "plain") : null);
    }
  }

  async function load() {
    const request = ++listRequest;
    try {
      const data = await api("vera/duplicates");
      if (request !== listRequest) return;
      const selected = items[at];
      items = data.items;
      const retained = selected ? items.findIndex(item =>
        (item.a === selected.a && item.b === selected.b) || (item.a === selected.b && item.b === selected.a)) : -1;
      if (retained >= 0) at = retained;
      else keep = null;
      await show();
    } catch (error) {
      if (request === listRequest) head.textContent = error.message;
    }
  }

  const analyze = button("Поискать новые пары", async () => {
    analyze.disabled = true;
    try {
      const result = await api("vera/duplicates/analyze", {});
      toast(result.started ? "Вера ищет новые пары, это займёт несколько минут" : "Поиск уже идёт");
    } catch (error) { toast(error.message); } finally { analyze.disabled = false; }
  }, "plain");
  const rosterNote = h("p", { class: "muted", role: "status", hidden: true });
  const showRoster = (running, last) => {
    const numbers = last && `групп ${last.chats}, людей ${last.people}, ошибок ${last.errors}, список участников закрыт в ${last.skipped}.`;
    rosterNote.textContent = running
      ? `Опрос групп идёт, примерно 20 секунд на группу. Итог покажет «Состояние опроса».${numbers ? ` Прошлый, ${stamp(last.finished_at)}: ${numbers}` : ""}`
      : numbers ? `Опрос групп сейчас не идёт. Последний, ${stamp(last.finished_at)}: ${numbers}` : "Состояние опроса неизвестно: свежего итога нет.";
    rosterNote.hidden = false;
  };
  const rosterStatus = button("Состояние опроса", async () => {
    rosterStatus.disabled = true;
    try {
      const { running, last } = await api("vera/duplicates/roster-sync");
      showRoster(running, last);
    } catch (error) {
      rosterNote.textContent = error.message;
      rosterNote.hidden = false;
    } finally { rosterStatus.disabled = false; }
  }, "plain");
  const roster = button("Подтянуть участников групп", () => modal("Опросить участников групп?",
    form("Запустить опрос", async (close) => {
      const { started, last } = await api("vera/duplicates/roster-sync", {});
      showRoster(true, last);
      if (close()) toast(started ? "Опрос групп запущен" : "Опрос групп уже идёт");
    }, box("note", "Вера медленно, от вашего имени в Telegram, спросит список участников рабочих групп и добавит в «Люди» тех, кто ни разу не писал. Сообщений никому не отправляет."))), "plain");
  root.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Дубли"), box("toolbar", analyze, roster, rosterStatus), rosterNote, head, stage));
  load();
  return { refresh: ({ keepInput = true } = {}) => keepInput || busy ? true : load() };
}
