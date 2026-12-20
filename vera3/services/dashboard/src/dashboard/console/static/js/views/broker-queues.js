/** Брокер → Цепочки. */
import { api, box, button, h, icon, number, usd } from "../kit.js";
import { pickStepModel } from "./broker-step-model.js";
import { stepHandle } from "./broker-step-order.js";

const base = "studio/broker/queues";
const enc = encodeURIComponent;
const CAPABILITIES = ["chat:fast", "chat:smart", "chat:sales", "chat:code", "chat:edit", "chat:batch",
  "structured", "prefilter", "translate", "vision"];
const STATUS = { active: "включена", draft: "черновик", retired: "снята", builtin: "встроенная" };
const KIND = { system: "Системная", agent: "Для агента", request_type: "Для типа запроса" };
const percent = share => Math.round(share * 100) + "%";
const subscription = provider => provider === "codex-sub" || provider === "claude-sub";
const modelName = s => s.model?.startsWith(s.provider + "/") ? s.model : [s.provider, s.model].filter(Boolean).join(" / ");
const stepText = s => modelName(s) + (s.tier === "free" ? " · бесплатно" : s.tier === "paid" ? " · платно" : "")
  + " · " + s.timeout_ms / 1000 + " с" + (s.follow_latest ? " · автообновление" : "");
const archived = q => q.kind !== "system" && q.active_version == null &&
  q.versions.length > 0 && q.versions.every(v => v.status === "retired");
const editable = q => q.kind !== "system" || q.editable === true;

const opId = () => crypto.randomUUID().replaceAll("-", "");   // one id per click

export function brokerQueues(root, ctx) {
  let queues = [], current = null, stats, checks = {}, busy = false;
  let showArchive = false, requested = ctx?.params?.name || null;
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
    const archivedCount = queues.filter(archived).length;
    const visible = showArchive ? queues : queues.filter(q => !archived(q));
    list.replaceChildren(...visible.map(q => {
      const active = q.versions.find(v => v.version === q.active_version);
      return h("button", { type: "button", class: "bq-row" + (current?.name === q.name ? " bq-on" : ""),
        onclick: () => select(q.name) },
        h("strong", {}, q.name), h("small", {}, active ? active.capability + " · v" + active.version : "нет активной версии"),
        h("small", {}, active ? active.steps.map(s => s.model?.split("/").at(-1) || s.provider).join(" → ") : ""));
    }));
    if (archivedCount) list.append(button(showArchive ? "Скрыть архив" : "Архив · " + archivedCount, () => {
      showArchive = !showArchive;
      if (!showArchive && current && archived(current)) void select(visible.find(q => !archived(q))?.name);
      else renderList();
    }, "bq-archive"));
  }
  async function load(keep = current?.name) {
    await run("Загружаем цепочки…", async () => {
      queues = await api(base);
      say("");
      const selected = queues.find(q => q.name === (requested || keep)) ||
        queues.find(q => q.name === "agent.office" && q.active_version != null) ||
        queues.find(q => !archived(q));
      requested = null;
      if (selected) {
        if (archived(selected)) showArchive = true;
        void select(selected.name);
      }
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
      box("bq-head", h("h3", {}, q.name), h("small", {}, KIND[q.kind] || q.kind),
        button("Откатить", () => rollback(q), "bq-rollback", "refresh")),
      q.kind === "system" ? box("bq-locked", h("small", {},
        "Системная цепочка для обычного чата всех проектов.")) : null,
      statsBlock(), versionsBlock(q), editable(q) ? editor(q) : null);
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
          v.status === "active" || !editable(q) ? null : button("Включить", () => activate(q, v), "bq-activate", "play")));
    });
    return box("bq-versions", ...rows);
  }
  function checkResult(result) {
    if (result.problems.length) return box("bq-problems", ...result.problems.map(p => h("small", {}, p)));
    return box("bq-check-result", h("strong", {}, "Правила соблюдены, запросы к поставщикам не отправлялись"),
      ...result.steps.map(s => h("small", {},
        `${s.step}. ${modelName(s)} · ${Math.round(s.timeout_ms / 1000)} с`)));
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
    return stepsForm(q.name, source, true, q.kind === "system");
  }
  function stepsForm(name, source, existing, system = false) {
    const steps = (source?.steps?.length ? source.steps : [{ provider: "", timeout_ms: 8000 }]).map(s => ({ ...s }));
    const nameInput = existing ? null : h("input", { name: "name", placeholder: "agent.triage", "aria-label": "Имя цепочки" });
    const kindSelect = existing ? null : h("select", { "aria-label": "Тип" },
      ...["agent", "request_type"].map(k => h("option", { value: k }, KIND[k])));
    const options = [...new Set([...CAPABILITIES, ...(source ? [source.capability] : [])])];
    const cap = h("select", { "aria-label": "Тип запроса", disabled: system }, ...options.map(c => h("option", { value: c }, c)));
    cap.value = source?.capability || "chat:fast";
    const deadline = h("input", { type: "number", min: "1", step: "1", "aria-label": "Дедлайн, с", value: (source?.deadline_ms ?? 30000) / 1000 });
    const conc = h("input", { type: "number", min: "1", step: "1", placeholder: "без лимита", "aria-label": "Параллельность", value: source?.max_concurrency ?? "" });
    const budget = h("input", { type: "number", min: "0", step: "any", placeholder: "без лимита",
      "aria-label": "Дневной бюджет, USD", value: source?.budget_usd_day ?? "" });
    const json = h("input", { type: "checkbox", checked: !!source?.json_required });
    const personal = h("input", { type: "checkbox", checked: source?.data_policy === "no_personal" });
    const note = h("input", { "aria-label": "Заметка", placeholder: "Что меняем", maxlength: "2000" });
    const rows = box("bq-edit-steps");
    const add = button("Добавить шаг", () => { steps.push({ provider: "", timeout_ms: 8000 }); drawSteps(); }, "bq-add", "plus");
    function move(from, to) {
      if (to < 0 || to >= steps.length || from === to) return;
      const [step] = steps.splice(from, 1);
      steps.splice(to, 0, step);
      drawSteps();
      rows.children[to].querySelector(".bq-grip")?.focus({ preventScroll: true });
      say(`Шаг перемещён на позицию ${to + 1}`);
    }
    function drawSteps() {
      add.disabled = steps.length >= (system ? 20 : 6);
      rows.replaceChildren(...steps.map((s, i) => {
        const set = (key, val) => { if (val === "" || val == null) delete s[key]; else s[key] = val; };
        const followInput = h("input", { type: "checkbox", checked: !!s.follow_latest,
          onchange: event => set("follow_latest", event.target.checked ? true : null) });
        const follow = h("label", { class: "bq-check-label bq-follow", hidden: !subscription(s.provider) },
          followInput, "Автообновление в рамках семейства");
        return box("bq-edit-step", stepHandle(i, rows, move),
          h("input", { value: s.provider, placeholder: "поставщик", "aria-label": "Поставщик",
            oninput: e => {
              set("provider", e.target.value.trim());
              follow.hidden = !subscription(s.provider);
              if (follow.hidden) {
                followInput.checked = false;
                set("follow_latest", null);
              }
            } }),
          box("bq-model-input",
            h("input", { value: s.model || "", placeholder: "Модель по умолчанию", "aria-label": "Модель",
              oninput: e => set("model", e.target.value.trim()) }),
            button("Выбрать модель", () => pickStepModel(cap.value, s, model => {
              if (s.provider !== model.owned_by) {
                set("tier", null);
                set("follow_latest", null);
              }
              set("provider", model.owned_by);
              set("model", model.id);
              drawSteps();
            }), "bq-model-picker", "search")),
          h("select", { "aria-label": "Ключи", onchange: e => set("tier", e.target.value) },
            ...[["", "любые ключи"], ["free", "free"], ["paid", "paid"]].map(([v, t]) => h("option", { value: v, selected: (s.tier || "") === v }, t))),
          h("input", { type: "number", min: "0.2", step: "0.1", value: s.timeout_ms / 1000, "aria-label": "Таймаут шага, с",
            oninput: e => { s.timeout_ms = Math.round(Number(e.target.value) * 1000); } }),
          steps.length > 1 ? h("button", { type: "button", class: "bq-del",
            "aria-label": "Удалить шаг " + (i + 1), onclick: () => { steps.splice(i, 1); drawSteps(); } },
          icon("close", 16)) : null, follow);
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
        ...(budget.value !== "" ? { budget_usd_day: budget.valueAsNumber } : {}),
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
        h("label", {}, "Параллельность", conc), h("label", {}, "Дневной бюджет, USD", budget)),
      rows,
      add,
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
  return {
    refresh: ({ keepInput } = {}) => { if (!keepInput && !busy) return load(); },
    aim: ({ name } = {}) => {
      const chain = queues.find(q => q.name === name);
      if (chain) {
        if (archived(chain)) showArchive = true;
        return select(name);
      }
      if (name) {
        requested = name;
        if (!busy) return load();
      }
    },
  };
}
