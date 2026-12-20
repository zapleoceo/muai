/** Брокер → Цепочки. */
import { api, box, button, h, icon, number, usd } from "../kit.js";

const base = "studio/broker/queues";
const enc = encodeURIComponent;
const CAPABILITIES = ["chat:fast", "chat:smart", "chat:sales", "chat:code", "chat:edit", "chat:batch",
  "structured", "prefilter", "translate", "vision"];
const STATUS = { active: "включена", draft: "черновик", retired: "снята", builtin: "встроенная" };
const percent = share => Math.round(share * 100) + "%";
const subscription = provider => provider === "codex-sub" || provider === "claude-sub";
const stepText = s => s.provider + (s.model ? "/" + s.model : "") + " " + s.timeout_ms / 1000 + " с"
  + (s.follow_latest ? " · Автообновление" : "");

const opId = () => crypto.randomUUID().replaceAll("-", "");   // one id per click

export function brokerQueues(root) {
  let queues = [], current = null, stats, checks = {}, busy = false;
  const status = h("div", { class: "bq-status", role: "status", "aria-live": "polite" });
  const list = box("bq-list"), detail = box("bq-detail");
  root.replaceChildren(box("bq-wrap",
    box("bq-bar", icon("links", 19), h("h2", {}, "Цепочки Брокера"),
      button("Обновить", () => load(), "bq-reload", "refresh"),
      button("Новая цепочка", () => newQueue(), "bq-new", "plus")),
    status, box("bq-body", list, detail)));

  function say(text, error = false) {
    status.textContent = text;
    status.classList.toggle("bq-error", error);
  }
  async function run(label, fn) {
    if (busy) return;
    busy = true;
    say(label);
    try { await fn(); } catch (err) { say(err.message, true); } finally { busy = false; }
  }
  function renderList() {
    list.replaceChildren(...queues.map(q => {
      const active = q.versions.find(v => v.version === q.active_version);
      return h("button", { type: "button", class: "bq-row" + (current?.name === q.name ? " bq-on" : ""),
        onclick: () => select(q.name) },
        h("strong", {}, q.name), h("small", {}, active ? active.capability + " · v" + active.version : "нет активной версии"),
        h("small", {}, active ? active.steps.map(s => s.provider).join(" → ") : ""));
    }));
  }
  async function load(keep = current?.name) {
    await run("Загружаем цепочки…", async () => {
      queues = await api(base);
      say("");
      if (keep && queues.some(q => q.name === keep)) void select(keep);
      else renderList();
    });
  }
  async function select(name) {
    current = queues.find(q => q.name === name) || null;
    renderList();
    await loadStats(current);
  }
  async function loadStats(chain) {
    stats = undefined;
    renderDetail();
    if (!chain) return;
    const result = await api(`${base}/${enc(chain.name)}/stats`).catch(() => null);
    if (current !== chain) return;
    stats = result;
    detail.querySelector(".bq-stats")?.replaceWith(statsBlock());
  }
  function apply(updated, text) {
    queues = queues.some(q => q.name === updated.name)
      ? queues.map(q => q.name === updated.name ? updated : q) : [...queues, updated];
    current = updated;
    renderList();
    void loadStats(updated);
    say(text);
  }

  function renderDetail() {
    if (!current) return void detail.replaceChildren(box("bq-empty", "Выберите цепочку или создайте новую."));
    const q = current;
    const canRollback = q.rollback_to != null;
    detail.replaceChildren(
      box("bq-head", h("h3", {}, q.name), h("small", {}, q.kind),
        button("Откатить", () => rollback(q), "bq-rollback", "refresh")),
      q.kind === "system" ? box("bq-locked", h("small", {},
        "Системная цепочка для обычного чата всех проектов. Если её версию уже меняли, можно сделать откат.")) : null,
      statsBlock(), versionsBlock(q), q.kind === "system" ? null : editor(q));
    detail.querySelector(".bq-rollback").disabled = !canRollback;
  }
  function statsBlock() {
    if (stats === undefined) return box("bq-stats", h("small", {}, "Расход за сутки загружается…"));
    if (stats === null) return box("bq-stats", h("small", {}, "Данные о расходе временно недоступны."));
    return box("bq-stats",
      h("small", {}, `За сутки: ${number(stats.jobs)} заданий, расход ${usd(stats.spend_usd)}`),
      ...stats.answered.map(a => h("small", {}, `${a.step} — ${a.count} (${percent(a.share)})`)));
  }
  function versionsBlock(q) {
    const rows = [...q.versions].reverse().map(v => {
      const key = q.name + ":" + v.version, result = checks[key];
      return box("bq-version",
        box("bq-vhead", h("strong", {}, "v" + v.version), h("span", { class: "bq-badge bq-" + v.status }, STATUS[v.status] || v.status),
          h("small", {}, `${v.capability} · дедлайн ${v.deadline_ms / 1000} с`)),
        h("div", { class: "bq-steps" }, v.steps.map((s, i) => `${i + 1}. ${stepText(s)}`).join("  ·  ")),
        v.note ? h("small", {}, v.note) : null,
        v.problems.length ? box("bq-problems", ...v.problems.map(p => h("small", {}, p))) : null,
        result ? checkResult(result) : null,
        v.version === 0 ? null : box("bq-actions",
          button("Проверить", () => check(q, v), "bq-check", "check"),
          v.status === "active" || q.kind === "system" ? null : button("Включить", () => activate(q, v), "bq-activate", "play")));
    });
    return box("bq-versions", ...rows);
  }
  function checkResult(result) {
    if (result.problems.length) return box("bq-problems", ...result.problems.map(p => h("small", {}, p)));
    return box("bq-check-result", h("strong", {}, "Правила соблюдены, запросы к поставщикам не отправлялись"),
      ...result.steps.map(s => h("small", {},
        `${s.step}. ${s.provider}${s.model ? "/" + s.model : ""}, лимит ${Math.round(s.timeout_ms / 1000)} с`)));
  }
  const url = (q, v, action) => `${base}/${enc(q.name)}/versions/${v.version}/${action}`;
  const check = (q, v) => run("Проверяем правила…", async () => {
    checks[q.name + ":" + v.version] = await api(url(q, v, "check"), {});
    renderDetail();
    say("");
  });
  const activate = (q, v) => {
    if (!window.confirm(`Включить версию ${v.version} цепочки «${q.name}»? Новые задания пойдут по ней сразу.`)) return;
    return run("Включаем…", async () => apply(await api(url(q, v, "activate"), { op: opId() }), `Версия ${v.version} включена`));
  };
  const rollback = q => {
    const target = q.rollback_to === 0 ? (q.kind === "system" ? "встроенную цепочку" : "выключенное состояние") : "версию " + q.rollback_to;
    if (!window.confirm(`Откатить цепочку «${q.name}» с версии ${q.active_version} на ${target}?`)) return;
    return run("Откатываем…", async () => apply(await api(`${base}/${enc(q.name)}/rollback`,
      { expected_current: q.active_version, to: q.rollback_to, op: opId() }), "Цепочка откатена"));
  };

  function editor(q) {
    const source = q.versions.find(v => v.version === q.active_version && v.version > 0)
      || [...q.versions].reverse().find(v => v.version > 0) || q.versions[0] || null;
    return stepsForm(q.name, source, true);
  }
  function stepsForm(name, source, existing) {
    const steps = (source?.steps?.length ? source.steps : [{ provider: "", timeout_ms: 8000 }]).map(s => ({ ...s }));
    const nameInput = existing ? null : h("input", { name: "name", placeholder: "agent.triage", "aria-label": "Имя цепочки" });
    const kindSelect = existing ? null : h("select", { "aria-label": "Тип" },
      ...["agent", "request_type"].map(k => h("option", { value: k }, k)));
    const cap = h("select", { "aria-label": "Тип запроса" }, ...CAPABILITIES.map(c => h("option", { value: c }, c)));
    cap.value = source?.capability || "chat:fast";
    const deadline = h("input", { type: "number", min: "1", step: "1", "aria-label": "Дедлайн, с", value: (source?.deadline_ms ?? 30000) / 1000 });
    const conc = h("input", { type: "number", min: "1", step: "1", placeholder: "без лимита", "aria-label": "Параллельность", value: source?.max_concurrency ?? "" });
    const json = h("input", { type: "checkbox", checked: !!source?.json_required });
    const personal = h("input", { type: "checkbox", checked: source?.data_policy === "no_personal" });
    const note = h("input", { "aria-label": "Заметка", placeholder: "Что меняем", maxlength: "2000" });
    const rows = box("bq-edit-steps");
    function drawSteps() {
      rows.replaceChildren(...steps.map((s, i) => {
        const set = (key, val) => { if (val === "" || val == null) delete s[key]; else s[key] = val; };
        const follow = h("label", { class: "bq-check-label bq-follow", hidden: !subscription(s.provider) },
          h("input", { type: "checkbox", checked: !!s.follow_latest,
            onchange: e => set("follow_latest", e.target.checked ? true : null) }),
          "Автообновление в рамках семейства");
        return box("bq-edit-step", h("b", {}, String(i + 1)),
          h("input", { value: s.provider, placeholder: "поставщик", "aria-label": "Поставщик",
            oninput: e => {
              set("provider", e.target.value.trim());
              follow.hidden = !subscription(s.provider);
              if (follow.hidden) {
                follow.querySelector("input").checked = false;
                set("follow_latest", null);
              }
            } }),
          h("input", { value: s.model || "", placeholder: "модель (любая)", "aria-label": "Модель", oninput: e => set("model", e.target.value.trim()) }),
          h("select", { "aria-label": "Ключи", onchange: e => set("tier", e.target.value) },
            ...[["", "любые ключи"], ["free", "free"], ["paid", "paid"]].map(([v, t]) => h("option", { value: v, selected: (s.tier || "") === v }, t))),
          h("input", { type: "number", min: "0.2", step: "0.1", value: s.timeout_ms / 1000, "aria-label": "Таймаут шага, с",
            oninput: e => { s.timeout_ms = Math.round(Number(e.target.value) * 1000); } }),
          steps.length > 1 ? button("", () => { steps.splice(i, 1); drawSteps(); }, "bq-del", "close") : null,
          follow);
      }));
    }
    drawSteps();
    const save = async event => {
      event.preventDefault();
      const target = existing ? name : nameInput.value.trim();
      if (!target) return say("Укажите имя цепочки", true);
      const body = {
        capability: cap.value, steps: steps.map(s => ({ ...s, timeout_ms: s.timeout_ms || 8000 })),
        deadline_ms: Math.round(Number(deadline.value) * 1000), json_required: json.checked,
        data_policy: personal.checked ? "no_personal" : "personal_ok",
        ...(conc.value ? { max_concurrency: Number(conc.value) } : {}),
        ...(note.value.trim() ? { note: note.value.trim() } : {}),
        ...(!existing ? { kind: kindSelect.value } : {}),
      };
      await run("Сохраняем черновик…", async () => {
        const saved = await api(`${base}/${enc(target)}/versions`, body);
        apply(saved, "Черновик сохранён. Проверьте его и включите.");
      });
    };
    return h("form", { class: "bq-edit", onsubmit: save },
      h("h4", {}, existing ? "Новая версия" : "Новая цепочка"),
      existing ? null : box("bq-edit-top", h("label", {}, "Имя", nameInput), h("label", {}, "Тип", kindSelect)),
      box("bq-edit-top", h("label", {}, "Запрос", cap), h("label", {}, "Дедлайн, с", deadline),
        h("label", {}, "Параллельность", conc)),
      rows,
      button("Добавить шаг", () => { if (steps.length < 5) { steps.push({ provider: "", timeout_ms: 8000 }); drawSteps(); } }, "bq-add", "plus"),
      box("bq-edit-top", h("label", { class: "bq-check-label" }, json, "Ответ строго JSON"),
        h("label", { class: "bq-check-label" }, personal, "Без личных данных")),
      h("label", {}, "Заметка", note),
      h("button", { type: "submit", class: "bq-save" }, icon("check"), "Сохранить черновик"));
  }
  function newQueue() {
    current = null;
    renderList();
    detail.replaceChildren(stepsForm("", null, false));
  }
  load();
  return { refresh: ({ keepInput } = {}) => { if (!keepInput && !busy) return load(); } };
}
