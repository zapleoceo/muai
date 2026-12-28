/** «Согласования»: разрушительные правки агентов и факты агента поиска ждут решения владельца.
 * Пакетное решение — это те же одиночные запросы по очереди: каждое предложение применяется,
 * откатывается и ошибается отдельно. */
import { api, box, button, dialogSheet, fill, form, h, stamp, sub, toast } from "../kit.js";

function previewText(item) {
  const p = item.preview ?? {};
  if (item.tool === "entity_merge" && p.keep) {
    return `Оставить ${p.keep.name} (№${p.keep.id}), влить: ${(p.drops ?? []).map((d) => `${d.name} (№${d.id})`).join(", ")}`;
  }
  if (item.tool === "hide_event" && p.source) return `Событие №${item.target_id} (${p.source}): ${p.excerpt ?? ""}`;
  if (item.tool === "relationship_retire" && p.predicate) {
    return [`Связь №${item.target_id}: №${p.subject_entity_id} → №${p.object_entity_id}, ${p.predicate}`,
      p.fact, item.reason && `Причина: ${item.reason}`].filter(Boolean).join(". ");
  }
  return item.reason ?? "";
}

const entries = (data) => [
  ...data.proposals.map((p) => ({ kind: "proposal", id: p.id, ref: `предложение №${p.id}`, title: p.title,
    text: previewText(p), meta: `№${p.id} · предложил ${p.client} · ${stamp(p.created_at)}` })),
  ...data.memories.map((m) => ({ kind: "memory", id: m.id, ref: `факт, событие №${m.id}`, title: "Запомнить факт",
    text: m.text, meta: `событие №${m.id} · записал агент поиска · ${stamp(m.occurred_at)}` })),
].map((entry) => ({ ...entry, key: `${entry.kind}-${entry.id}` }));

const record = (entry) => box("record stack", h("b", {}, entry.title),
  entry.text && h("div", { class: "story-text" }, entry.text), sub(entry.meta));

export function approvalsView(root) {
  const bar = box("toolbar"), failures = box("stack"), list = box("stack");
  const picked = new Set();
  let shown = [];
  let busy = false;

  const send = (entry, approve) => api("vera/approvals/decide", { kind: entry.kind, id: entry.id, approve });

  function lock(on) {
    busy = on;
    bar.inert = list.inert = on;
  }

  async function decide(entry, approve) {
    if (busy) return;
    lock(true);
    try {
      await send(entry, approve);
      toast(approve ? "Подтверждено" : "Отклонено");
    } catch (error) { toast(error.message); } finally { lock(false); }
    await load();
  }

  async function decideMany(chosen, approve) {
    if (busy) return;
    lock(true);
    const errors = [];
    let done = 0;
    failures.replaceChildren();
    for (const [index, entry] of chosen.entries()) {
      fill(bar, h("p", { role: "status" }, `${approve ? "Подтверждаю" : "Отклоняю"} ${index + 1} из ${chosen.length}…`));
      try {
        await send(entry, approve);
        picked.delete(entry.key);
        done += 1;
      } catch (error) {
        errors.push(`${entry.ref}: ${error.message}`);
        // Без входа остальные запросы тоже не пройдут: они остаются выбранными.
        if (error.status === 401) break;
      }
    }
    lock(false);
    const left = chosen.length - done;
    toast(`${approve ? "Подтверждено" : "Отклонено"}: ${done} из ${chosen.length}`, left ? "error" : "success");
    if (left) {
      fill(failures, h("div", { class: "error", role: "alert" }, h("p", {}, `Не выполнено: ${left}`),
        h("ul", {}, ...errors.map((text) => h("li", {}, text)))));
    }
    await load();
  }

  /** Диалог фиксирует список на момент открытия: решается ровно то, что в нём показано. */
  function confirmMany(approve) {
    const chosen = shown.filter((entry) => picked.has(entry.key));
    if (busy || !chosen.length) return;
    const verb = approve ? "Подтвердить" : "Отклонить";
    dialogSheet(`${verb} выбранные: ${chosen.length}?`, form(`${verb} ${chosen.length}`, async (close) => {
      close();
      await decideMany(chosen, approve);
    }, h("ul", { class: "rows" }, ...chosen.map((entry) => h("li", {}, record(entry))))));
  }

  function drawBar() {
    if (busy) return;
    const count = shown.filter((entry) => picked.has(entry.key)).length;
    const all = h("input", { type: "checkbox", name: "pick-all", checked: count > 0 && count === shown.length,
      indeterminate: count > 0 && count < shown.length,
      onchange: () => {
        for (const entry of shown) if (all.checked) picked.add(entry.key); else picked.delete(entry.key);
        for (const field of list.querySelectorAll("input[type=checkbox]")) field.checked = all.checked;
        drawBar();
      } });
    fill(bar, shown.length > 0 && h("label", { class: "approvals-pick" }, all, `Выбрать все (${shown.length})`),
      count > 0 && button(`Подтвердить выбранные (${count})`, () => confirmMany(true), "primary"),
      count > 0 && button(`Отклонить выбранные (${count})`, () => confirmMany(false), "plain"));
  }

  function line(entry) {
    const pick = h("input", { type: "checkbox", name: `pick-${entry.key}`, checked: picked.has(entry.key),
      "aria-label": `Выбрать ${entry.ref}`,
      onchange: () => { if (pick.checked) picked.add(entry.key); else picked.delete(entry.key); drawBar(); } });
    const row = record(entry);
    row.append(box("toolbar", button("Подтвердить", () => decide(entry, true), "primary"),
      button("Отклонить", () => decide(entry, false), "plain")));
    return h("li", { "data-key": entry.key, class: "approvals-row" }, pick, row);
  }

  function section(title, kind) {
    const rows = shown.filter((entry) => entry.kind === kind);
    return rows.length > 0 && h("section", {}, h("h2", {}, title), h("ul", { class: "rows" }, ...rows.map(line)));
  }

  async function load() {
    try {
      shown = entries(await api("vera/approvals"));
      const keys = new Set(shown.map((entry) => entry.key));
      for (const key of picked) if (!keys.has(key)) picked.delete(key);
      drawBar();
      if (!shown.length) list.replaceChildren(box("empty", "Ждущих решения нет"));
      else fill(list, section("Правки агентов", "proposal"), section("Факты от агента поиска", "memory"));
    } catch (error) { list.replaceChildren(h("p", { class: "error", role: "alert" }, error.message)); }
  }

  root.replaceChildren(h("div", { class: "page vera-page" }, h("h1", {}, "Согласования"),
    sub("Агенты читают чужие письма и чаты, поэтому разрушительные правки и записанные ими факты ждут вашего решения. Подтверждённое можно вернуть кнопкой «Вернуть» в карточке людей."),
    bar, failures, list));
  load();
  return { refresh: () => load() };
}
