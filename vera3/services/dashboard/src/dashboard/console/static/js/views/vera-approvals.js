/** «Согласования»: разрушительные правки агентов и факты агента поиска ждут решения владельца. */
import { api, box, button, h, stamp, sub, toast } from "../../studio/ui.js";

function previewText(item) {
  const p = item.preview ?? {};
  if (item.tool === "entity_merge" && p.keep) {
    return `Оставить ${p.keep.name} (№${p.keep.id}), влить: ${(p.drops ?? []).map((d) => `${d.name} (№${d.id})`).join(", ")}`;
  }
  if (item.tool === "hide_event" && p.source) return `Событие №${item.target_id} (${p.source}): ${p.excerpt ?? ""}`;
  return item.reason ?? "";
}

export function approvalsView(root) {
  const list = box("stack");
  let busy = false;

  function decide(kind, id, approve) {
    return async () => {
      if (busy) return;
      busy = true;
      try {
        await api("vera/approvals/decide", { kind, id, approve });
        toast(approve ? "Подтверждено" : "Отклонено");
      } catch (error) { toast(error.message); } finally { busy = false; }
      await load();
    };
  }

  function line(kind, id, title, text, meta) {
    const row = box("record stack", h("b", {}, title), text && h("div", { class: "story-text" }, text), sub(meta));
    row.append(box("toolbar", button("Подтвердить", decide(kind, id, true), "primary"), button("Отклонить", decide(kind, id, false), "plain")));
    return h("li", {}, row);
  }

  async function load() {
    try {
      const data = await api("vera/approvals");
      if (data.proposals.length + data.memories.length === 0) {
        list.replaceChildren(box("empty", "Ждущих решения нет"));
        return;
      }
      list.replaceChildren(
        data.proposals.length > 0 && h("section", {}, h("h2", {}, "Правки агентов"), h("ul", { class: "rows" },
          ...data.proposals.map((p) => line("proposal", p.id, p.title, previewText(p), `№${p.id} · предложил ${p.client} · ${stamp(p.created_at)}`)))),
        data.memories.length > 0 && h("section", {}, h("h2", {}, "Факты от агента поиска"), h("ul", { class: "rows" },
          ...data.memories.map((m) => line("memory", m.id, "Запомнить факт", m.text, `событие №${m.id} · записал агент поиска · ${stamp(m.occurred_at)}`)))));
    } catch (error) { list.replaceChildren(h("p", { class: "error", role: "alert" }, error.message)); }
  }

  root.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Согласования"),
    sub("Агенты читают чужие письма и чаты, поэтому разрушительные правки и записанные ими факты ждут вашего решения. Подтверждённое можно вернуть кнопкой «Вернуть» в карточке людей."), list));
  load();
  return { refresh: () => load() };
}
