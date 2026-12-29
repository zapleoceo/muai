/** GitHub reports on code. Only the Office can finish a task or change who holds it. */
import { h } from "../dom.js";
import { utcMs, when } from "../format.js";

const QA = {qa_submitted:"в очереди", qa_running:"идёт проверка", qa_fallback:"ждёт проверяющего",
  qa_passed:"принято", qa_rejected:"есть замечания", qa_deployed:"выпуск подтверждён"};
const CI = {missing:"нет запуска", running:"идёт", failed:"не прошёл", success:"прошёл"};
const REVIEW = {pass:"PASS", block:"BLOCK", pending:"нет решения"};
const RELEASE = {unverified:"Слияние нужно сверить", merged:"В основной ветке · выпуск не подтверждён",
  running:"Идёт выпуск", failed:"Сбой выпуска", deployed:"Выпущено"};

export function stage(r) {
  if (r.sync === "error") return "GitHub недоступен · повторим автоматически";
  if (r.sync === "pending") return "Ждём сверки с GitHub";
  if (r.sync === "stale") {
    const warning = "Данные устарели · нужна сверка";
    if (!r.state || utcMs(r.checked) === null) return warning;
    const last = confirmedStage(r);
    return last ? warning + " · На " + when(r.checked) + " — " + last : warning;
  }
  return confirmedStage(r) || "Ждём сверки с GitHub";
}

function confirmedStage(r) {
  if (r.ambiguous) return "Уточнить ссылку · версия не совпадает";
  if (r.state === "closed") return "Закрыт без слияния";
  if (r.state === "other") return "Проверить целевую ветку";
  if (r.state === "draft") return "Черновик";
  if (r.state === "merged") {
    const conflict = r.changed ? " · другая версия" : r.qa && !["qa_passed", "qa_deployed"].includes(r.qa)
      ? " · сверить с ОТК" : "";
    return RELEASE[r.release] && RELEASE[r.release] + conflict;
  }
  if (r.changed) return "Новый коммит · сверить версию";
  if (r.review === "block" || r.qa === "qa_rejected") return "Нужны исправления";
  if (r.ci !== "success") return CI[r.ci] && "CI · " + CI[r.ci];
  if (r.review !== "pass") return "Нужно ревью текущей версии";
  if (r.qa && !["qa_passed", "qa_deployed"].includes(r.qa)) return "Ревью пройдено · ждём ОТК";
  return "Проверки пройдены · ждём слияния";
}

const linkOf = (r) => (path, text) => h("a", {href: "https://github.com/zapleoceo/" + r.repo + path, target:"_blank", rel:"noopener noreferrer"}, text);
const titleOf = (r) => r.repo + " #" + r.pr;

function line(r) {
  const link = linkOf(r), title = titleOf(r), name = link("/pull/" + r.pr, title);
  const report = r.sha && [
    r.sha.slice(0, 8), r.ci_run ? link("/actions/runs/" + r.ci_run, "CI " + CI[r.ci]) : "CI " + CI[r.ci],
    "Ревью " + REVIEW[r.review], r.deploy_run && link("/actions/runs/" + r.deploy_run, RELEASE[r.release]),
    "Сверено " + when(r.checked),
  ];
  const facts = [r.qa && "ОТК · " + QA[r.qa], r.expected && "В задаче " + r.expected.slice(0, 8),
    ...(report || [])].filter(Boolean);
  return h("div", {class:"task-step", "data-key": title},
    h("b", {}, name), " · " + stage(r),
    facts.length ? h("small", {class:"task-by"}, ...facts.flatMap((x,i) => i ? [" · ", x] : [x])) : null);
}

/** Проверки, версии и прогоны каждого PR: для «Подробностей». */
export function revisions(item) {
  const rows = item.revisions;
  if (!rows?.length) return null;
  return h("div", {"data-key":"revisions", "aria-label":"GitHub"},
    rows.length > 1 ? h("b", {}, "Несколько PR · сверить связь с задачей") : null, ...rows.map(line));
}

/** Ссылки на PR и выкладку и этап словами, без версий и номеров прогонов. */
export function revisionLinks(item) {
  return (item.revisions ?? []).map((r) => h("li", {"data-key": titleOf(r)},
    linkOf(r)("/pull/" + r.pr, titleOf(r)), h("span", {}, stage(r)),
    r.deploy_run ? linkOf(r)("/actions/runs/" + r.deploy_run, "выкладка") : null));
}

/** The cache can change without a task event. Keep quiet refreshes away from hidden windows. */
export function watchRevisions(root, refresh) {
  const timer = setInterval(() => {
    if (!root.isConnected) clearInterval(timer);
    else if (!document.hidden && root.getClientRects().length && root.querySelector('[data-key="revisions"], [data-revisions]')) {
      void refresh();
    }
  }, 90000);
  return () => clearInterval(timer);
}
