/** «Ход разбора»: что приходит, что разбирается и сколько осталось. Пауза и лимит — те же, что в «Оповещениях». */
import { api, box, button, h, number, sub, toast } from "../kit.js";

const REFRESH_MS = 30000;

function eta(hours) {
  if (hours === null || hours === undefined) return "—";
  if (hours < 2) return `~${Math.round(hours * 60)} мин`;
  return hours < 48 ? `~${hours.toFixed(1)} ч` : `~${(hours / 24).toFixed(1)} дн`;
}

const cell = (title, big, ...notes) => box("tile stack", sub(title), h("b", { class: "figure-big" }, big), ...notes.map(sub));
const bar = (percent, text) => box("stack", sub(text), h("progress", { max: 100, value: percent, "aria-label": text }));

export function progressView(root) {
  const body = box("stack");
  const note = h("p", { class: "error", role: "alert" });
  let timer;
  let paused = false;
  // Поле лимита и его ряд живут дольше одного чтения: обновление раз в 30 с не стирает правку и фокус.
  let edited = false;
  const rate = h("input", { type: "number", min: 0, step: 50, placeholder: "пусто = без лимита", "aria-label": "Запросов в час",
    oninput: () => { edited = true; } });
  const state = h("b", {});
  const pause = button("", async () => {
    try { await api("studio/backfill", { paused: !paused }); await load(); } catch (error) { toast(error.message); }
  }, "plain");
  const toolbar = box("toolbar", state, pause, rate, button("Сохранить лимит", async () => {
    try {
      await api("studio/settings/backfill_max_per_hour", { value: Math.max(0, Number(rate.value) || 0) });
      edited = false;
      toast("Лимит сохранён");
      await load();
    } catch (error) { toast(error.message); }
  }, "plain"));

  async function load() {
    try {
      const d = await api("vera/progress");
      note.textContent = "";
      paused = d.paused;
      state.textContent = d.paused ? "Разбор на паузе" : "Разбор идёт";
      pause.textContent = d.paused ? "Продолжить" : "Поставить на паузу";
      if (!edited && document.activeElement !== rate) rate.value = d.max_per_hour > 0 ? d.max_per_hour : "";
      if (!toolbar.isConnected) body.append(toolbar);
      for (const node of [...body.children]) if (node !== toolbar) node.remove();
      body.append(
        box("source-grid",
          cell("Приходят события", `+${number(d.ingest_1h)} за час`, `${number(d.ingest_24h)} за 24 часа`),
          cell("Разбирает ИИ", `${number(d.triage_1h)} в час`, `${number(d.triage_24h)} за 24 часа`),
          cell("В очереди на разбор", number(d.triage.queue), `осталось ${eta(d.triage.eta_hours)}`,
            `ждут ${number(d.triage.pending)} · на повторе ${number(d.triage.retry)} · отказ ${number(d.triage.dead)}`),
          cell("Распознавание медиа", `${number(d.media.left)} осталось`, `осталось ${eta(d.media.eta_hours)}`,
            `в работе ${number(d.media.in_work)} · ${d.media.per_hour} в час`)),
        bar(d.triage.percent, `Разбор: сделано ${number(d.triage.done)} из ${number(d.triage.done + d.triage.queue)}`),
        bar(d.media.percent, `Медиа: ${number(d.media.total - d.media.left)} из ${number(d.media.total)}`),
        h("section", {}, h("h2", {}, "За последний час поступило"), d.sources_1h.length > 0
          ? box("toolbar", ...d.sources_1h.map((s) => h("span", { class: "tag" }, `${s.source}: +${number(s.count)}`)))
          : sub("За последний час событий не поступало")),
        h("section", {}, h("h2", {}, "Почтовые ящики"), d.gmail.length > 0
          ? h("ul", { class: "rows" }, ...d.gmail.map((g) => h("li", {}, `${g.email} · ${g.minutes_ago === null ? "ещё не опрашивался" : `опрос ${g.minutes_ago} мин назад`}`)))
          : sub("Ящиков нет")));
    } catch (error) {
      // Сессия закончилась: говорит плашка поверх экрана, данные остаются прежними.
      if (!error.session) note.textContent = error.message;
    }
  }

  function tick() {
    if (!root.isConnected) return;
    if (!root.closest("[hidden]") && !document.hidden) load();
    timer = setTimeout(tick, REFRESH_MS);
  }

  root.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Ход разбора"), note, body));
  load();
  timer = setTimeout(tick, REFRESH_MS);
  return { refresh: () => load(), stop: () => clearTimeout(timer) };
}
