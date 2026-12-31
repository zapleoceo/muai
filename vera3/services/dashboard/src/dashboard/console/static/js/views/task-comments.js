/** Комментарии к карточке: слова владельца и ответы на вопросы. Служебная история лежит отдельно. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { agentName, since } from "../ui.js";

const ON_SIGHT = 3;

function entries(card) {
  const own = (card.comments ?? []).map(({ id, at, text, rework }) => ({
    key: "note-" + id, at, who: agentName("owner"), text, mark: rework ? "вернул на доработку" : null }));
  const answers = card.questions.flatMap((q) => q.answers.map((answer, index) => ({
    key: `answer-${q.qid}-${index}`, at: answer.at, who: agentName(answer.by), text: answer.text,
    asked: `${agentName(q.asked_by)}: ${q.question}` })));
  return [...own, ...answers].sort((a, b) => since(a.at) - since(b.at));
}

const entryRow = ({ key, at, who, text, mark, asked }) => h("li", { "data-key": key },
  h("small", {}, [who, mark, when(at)].filter(Boolean).join(" · ")),
  asked ? h("p", { class: "task-asked" }, asked) : null, h("p", { class: "comment-text" }, text));

export function comments(card) {
  const rows = entries(card).map(entryRow);
  if (!rows.length) return null;
  const count = rows.length, rest = rows.splice(ON_SIGHT);
  return h("section", { class: "task-comments", "data-key": "comments" }, h("h2", { class: "task-label" }, "Комментарии · " + count),
    h("ul", { class: "bare" }, ...rows),
    rest.length ? h("details", { "data-key": "comments-rest" }, h("summary", {}, "ещё " + rest.length), h("ul", { class: "bare" }, ...rest)) : null);
}
