/** «Дубли»: пары карточек по одной. «Один человек» объединяет с предпросмотром, «Разные» запоминает отказ. */
import { api, box, button, fill, form, h, modal, stamp, sub, toast } from "../kit.js";
import { finished, movesLine } from "./vera-merge.js";

const KINDS = { suggestion: "Предложение Веры", username: "Одинаковый @username", email: "Одинаковый рабочий email" };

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
  let listRequest = 0;
  let pairRequest = 0;
  const PREFETCH = 2;
  const cache = new Map(); // ключ пары → запрос предпросмотра, начатый заранее
  const saves = new Map(); // ключ пары → решение, которое сохраняется или не сохранилось
  const notes = box("stack");
  const keyOf = (a, b) => (Number(a) < Number(b) ? `${a}-${b}` : `${b}-${a}`);
  const pairUrl = (item, keepId) => {
    const params = new URLSearchParams({ a: item.a, b: item.b });
    if (keepId) params.set("keep", String(keepId));
    return `vera/duplicates/pair?${params}`;
  };

  function prefetch() {
    for (let step = 1; step <= PREFETCH && step < items.length; step++) {
      const item = items[(at + step) % items.length];
      const key = keyOf(item.a, item.b);
      if (cache.has(key)) continue;
      const request = api(pairUrl(item));
      cache.set(key, request);
      request.catch(() => { if (cache.get(key) === request) cache.delete(key); });
    }
  }

  function renderNotes() {
    const rows = [...saves.values()];
    const saving = rows.filter((save) => save.state === "saving").length;
    const failed = rows.filter((save) => save.state !== "saving").map((save) => {
      if (save.state === "conflict") return box("toolbar",
        h("p", { class: "error", role: "alert" }, `Сверьте решение: ${save.label}. ${save.error}`),
        button("Обновить очередь", () => {
          if (saves.get(save.key) !== save) return;
          saves.delete(save.key);
          renderNotes();
          load({ quiet: true });
        }, "plain"));
      return box("toolbar",
        h("p", { class: "error", role: "alert" }, `Не сохранено: ${save.label} (${save.verb}). ${save.error}`),
        button("Повторить", () => { if (save.state === "failed") send(save); }, "plain"));
    });
    notes.replaceChildren(
      ...(saving ? [h("p", { class: "muted", role: "status" }, `Сохраняю решений: ${saving}`)] : []), ...failed);
  }

  async function send(save) {
    save.state = "saving";
    renderNotes();
    try {
      const result = await api(`vera/duplicates/${save.path}`, save.body);
      // Старый GET мог прочитать пару до подтверждения POST.
      ++listRequest;
      saves.delete(save.key);
      if (save.path === "merge") {
        cache.clear();
        finished(save.text, result.audit_ids, () => {});
      } else toast(save.text);
      renderNotes();
      if (![...saves.values()].some((row) => row.state === "saving")) load({ quiet: true });
    } catch (error) {
      save.state = error.status === 409 ? "conflict" : "failed";
      save.error = error.message;
      renderNotes();
      if (save.state === "conflict") load({ quiet: true });
    }
  }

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
    const key = keyOf(item.a, item.b);
    const ready = !keep && cache.get(key);
    if (!ready) stage.replaceChildren(h("p", { class: "muted" }, "Загрузка пары…"));
    try {
      const pair = await (ready || api(pairUrl(item, keep)));
      if (request !== pairRequest) return;
      keep = pair.keep;
      prefetch();
      const [first, second] = pair.people;
      const stay = pair.keep === first.id ? first : second;
      const drop = stay === first ? second : first;
      const act = (path, text, verb) => () => {
        const current = items[at];
        if (saves.has(key) || request !== pairRequest || !current || keyOf(current.a, current.b) !== key) return;
        const { a, b, suggestion_id } = current;
        const body = { a, b, keep: stay.id, ...(suggestion_id ? { suggestion_id } : {}) };
        saves.set(key, { key, path, text, verb, body, label: `${first.name} и ${second.name}`, state: "saving", error: "" });
        items.splice(at, 1);
        if (at >= items.length) at = 0;
        keep = null;
        cache.delete(key);
        show();
        send(saves.get(key));
      };
      fill(stage,
        box("vera-split", personBox(stay, "останется главной", pair.dossiers[stay.id]), personBox(drop, "вольётся", pair.dossiers[drop.id])),
        movesLine(pair.counts),
        ...pair.blockers.map((b) => h("p", { class: "error" }, String(b))),
        pair.would_be_refused && h("p", { class: "error", role: "alert" }, "Защита не позволит объединить: нужен ручной разбор."),
        box("toolbar",
          button("Это один человек", act("merge", "Карточки объединены", "объединение"), "primary"),
          button("Разные люди", act("reject", "Запомнил: это разные люди", "отказ от объединения"), "plain"),
          button("Поменять местами", () => { keep = drop.id; show(); }, "plain"),
          button("Пропустить", () => { at = (at + 1) % items.length; keep = null; show(); }, "plain")));
      if (pair.would_be_refused) stage.querySelector("button.primary").disabled = true;
    } catch (error) {
      if (request !== pairRequest) return;
      fill(stage, h("p", { class: "error", role: "alert" }, error.message),
        items.length > 1 ? button("Следующая пара", () => { at = (at + 1) % items.length; keep = null; show(); }, "plain") : null);
    }
  }

  async function load({ quiet = false } = {}) {
    const request = ++listRequest;
    try {
      const data = await api("vera/duplicates");
      if (request !== listRequest) return;
      const selected = items[at];
      // Пары с решением в пути или с ошибкой сохранения в очередь не возвращаем.
      items = data.items.filter((item) => !saves.has(keyOf(item.a, item.b)));
      const retained = selected ? items.findIndex(item => keyOf(item.a, item.b) === keyOf(selected.a, selected.b)) : -1;
      if (retained >= 0) at = retained;
      else keep = null;
      if (quiet && retained >= 0) {
        head.textContent = `${at + 1} из ${items.length} · ${KINDS[items[at].kind] ?? items[at].reason}${items[at].confidence ? ` · уверенность ${Math.round(items[at].confidence * 100)}%` : ""}`;
        prefetch();
        return;
      }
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
  root.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Дубли"), box("toolbar", analyze, roster, rosterStatus), rosterNote, notes, head, stage));
  load();
  return { refresh: ({ keepInput = true } = {}) => keepInput ? true : load() };
}
