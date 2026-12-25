/** «Это тот же человек» и «Связи не про него»: поиск, предпросмотр без записи, подтверждение, откат. */
import { api, box, button, fill, form, h, hide, input, modal, sub, toast } from "../kit.js";

/** Ключи `MergeReport.counts()`: всё, что переезжает к победителю. */
const COUNT_NAMES = { relationships_moved: "связей", entity_aliases_moved: "идентификаторов", merge_suggestions_moved: "предложений",
  event_entities_moved: "связей с событиями", event_entities_created: "ручных связей с событиями", memberships_moved: "членств",
  entity_nicknames_moved: "прозвищ", voice_speaker_map_moved: "голосов", entity_avatars_moved: "фото",
  identity_nodes_moved: "узлов личности", connection_suppressions_moved: "запретов на связь",
  inbox_items_moved: "входящих", fin_parties_moved: "контрагентов Финансов", knowledge_facts_moved: "фактов" };
const OUTCOMES = { retired: "такая уже есть, склеится", revived: "была погашена, вернётся" };

const personLine = (p) => `${p.name}${p.username ? " @" + p.username : ""} · №${p.id}`;
const failure = (root) => (error) => root.replaceChildren(h("p", { class: "error", role: "alert" }, error.message));

/** Защищённую пару сервер не считает (`counts` пуст): строки нет, причину покажет предупреждение. */
export function movesLine(counts) {
  if (!counts) return null;
  const names = Object.entries(counts).filter(([key]) => COUNT_NAMES[key]).map(([key, value]) => `${COUNT_NAMES[key]}: ${value}`);
  return sub(`Переедет: ${names.join(", ") || "ничего, кроме карточки"}`);
}

/** Итог с кнопкой «Вернуть»: доступна для последней правки людей в течение пяти минут. */
export function finished(title, ids, done) {
  done();
  modal(title, h("p", {}, "Готово."), box("toolbar", button("Вернуть", async () => {
    try {
      await api("vera/people/undo", { audit_ids: ids });
      toast("Возвращено");
      hide();
      done();
    } catch (error) { toast(error.message); }
  }, "plain"), button("Закрыть", hide, "primary")));
}

function mergePreview(current, other, keepId, done) {
  const root = modal("Объединить карточки", h("p", { class: "muted" }, "Считаю, что переедет…"));
  api("vera/people/merge/preview", { a: current.id, b: other.id, keep_id: keepId }, { write: false }).then((plan) => {
    const swap = button("Поменять местами", () => mergePreview(current, other, plan.keep.id === current.id ? other.id : current.id, done), "plain");
    fill(root, h("p", {}, `Останется главной: ${personLine(plan.keep)}`), h("p", {}, `Вольётся: ${personLine(plan.drop)}`),
      movesLine(plan.counts),
      ...plan.blockers.map((b) => h("p", { class: "error" }, String(b))),
      plan.would_be_refused && h("p", { class: "error", role: "alert" }, "Защита не позволит это объединение: в паре владелец или узел личности."),
      form("Объединить", async () => {
        if (plan.would_be_refused) throw new Error("Защита не позволит это объединение");
        const result = await api("vera/people/merge/apply", { keep_id: plan.keep.id, drop_id: plan.drop.id });
        finished("Карточки объединены", result.audit_ids, done);
      }, box("toolbar", swap)));
  }).catch(failure(root));
}

function movePreview(current, other, done) {
  const root = modal("Связи не про этого человека", h("p", { class: "muted" }, "Ищу связи из упоминаний имени…"));
  api("vera/people/move/preview", { from_id: current.id, to_id: other.id }, { write: false }).then((plan) => {
    if (plan.relationships.length === 0) {
      root.replaceChildren(h("p", {}, "Переносить нечего: нет связей, взятых из упоминаний имени."));
      return;
    }
    const rows = plan.relationships.map((r) => ({ r, check: h("input", { type: "checkbox", checked: true }) }));
    root.replaceChildren(h("p", {}, `${personLine(plan.from)} → ${personLine(plan.to)}`),
      form("Перенести отмеченные", async () => {
        const ids = rows.filter((row) => row.check.checked).map((row) => row.r.rel_id);
        if (ids.length === 0) throw new Error("Ничего не отмечено");
        const result = await api("vera/people/move/apply", { from_id: current.id, to_id: other.id, rel_ids: ids });
        finished(`Связей перенесено: ${ids.length}`, result.audit_ids, done);
      }, ...rows.map(({ r, check }) => h("label", { class: "row" }, check,
        h("span", {}, `${r.other_name}: ${r.predicate}${OUTCOMES[r.outcome] ? " (" + OUTCOMES[r.outcome] + ")" : ""}`)))));
  }).catch(failure(root));
}

/** Поиск второй карточки по имени, нику или почте. Ничего не меняется до подтверждения. */
export function mergeDialog(current, done) {
  const query = input("Имя, ник или почта", { type: "search", maxLength: 80, "aria-label": "Кого искать" });
  const results = box("stack");
  let sequence = 0;
  query.oninput = async () => {
    const mine = ++sequence;
    if (query.value.trim().length < 2) { results.replaceChildren(); return; }
    try {
      const found = await api(`vera/people/search?q=${encodeURIComponent(query.value.trim())}&exclude=${current.id}`);
      if (mine !== sequence) return;
      results.replaceChildren(...found.people.map((p) => box("row between wrap", h("span", {}, personLine(p)),
        box("toolbar", button("Это он", () => mergePreview(current, p, null, done), "plain"),
          button("Связи про него", () => movePreview(current, p, done), "plain")))),
      ...(found.people.length === 0 ? [sub("Никого не нашлось")] : []));
    } catch (error) { results.replaceChildren(h("p", { class: "error" }, error.message)); }
  };
  modal(`${current.name}: объединить или перенести связи`, query, results,
    sub("«Это он» — тот же человек, карточки объединятся. «Связи про него» — связи из упоминаний имени уйдут на другую карточку."));
}
