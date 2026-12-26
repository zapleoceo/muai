/** Брокер → Цепочки: шаги формы, их порядок, модели и таймауты. Всё состояние — в объекте формы. */
import { box, button, h, icon } from "../kit.js";
import { OPENCODE_TIMEOUT_MS, STEP_TIMEOUT_MS, SUBSCRIPTION_TIMEOUT_MS, followable, setModelTier, subscription, videoStepTimeout } from "./broker-queue-calc.js";
import { stepModelSelect } from "./broker-step-model.js";
import { stepHandle } from "./broker-step-order.js";

export function addStepButton(form) {
  return button("Добавить шаг", () => {
    const { draft, deadline } = form;
    if (draft === form.videoDraft) {
      const { used, timeout } = videoStepTimeout(draft.steps);
      if (!(timeout >= 200)) return form.screen.say("Уменьшите таймауты в параметрах. Общий предел — 3600 с.", true);
      draft.steps.push({provider:"", tier:"paid", timeout_ms:timeout});
      if (deadline.valueAsNumber * 1000 < used + timeout) {
        deadline.value = (used + timeout) / 1000;
        form.screen.say("Дедлайн увеличен до " + deadline.value + " с по сумме таймаутов.");
      }
    } else draft.steps.push({ provider: "", timeout_ms: STEP_TIMEOUT_MS });
    drawSteps(form);
  }, "plain bq-add", "plus");
}

function move(form, from, to) {
  const { steps } = form.draft;
  if (to < 0 || to >= steps.length || from === to) return;
  const [step] = steps.splice(from, 1);
  steps.splice(to, 0, step);
  drawSteps(form);
  form.rows.children[to].querySelector(".bq-grip")?.focus({ preventScroll: true });
  form.screen.say(`Шаг перемещён на позицию ${to + 1}`);
}

export function drawSteps(form) {
  const { rows, cap, ownTimeout } = form;
  const { steps } = form.draft;
  const video = form.draft === form.videoDraft;
  const agent = form.agent;
  form.add.disabled = steps.length >= (form.system ? 20 : 6);
  const manualRows = [];
  rows.replaceChildren(...steps.map((s, i) => {
    const pick = stepModelSelect(agent && !form.source ? "agent" : cap.value, s, i, model => {
      const before = s.provider;
      if (s.provider !== model.owned_by) delete s.follow_latest;
      s.provider = model.owned_by;
      s.model = model.id;
      if (video) s.tier = "paid";
      else {
        setModelTier(s, model);
        subscriptionTimeout(before);
        provider.value = s.provider;
        modelId.value = s.model;
        updateFollow();
      }
    });
    const row = box("bq-edit-step", stepHandle(i, rows, (from, to) => move(form, from, to)),
      pick.control, agent && h("span", { class: "bq-step-time" }), h("button", { type: "button", class: "bq-del", hidden: steps.length < 2, disabled: steps.length < 2,
        "aria-label": "Удалить шаг " + (i + 1), onclick: () => { steps.splice(i, 1); drawSteps(form); if (!form.agent) form.restoreDeadline(); } },
      icon("close", 16)), pick.note);
    if (video) return row;
    const followInput = h("input", { type: "checkbox", checked: !!s.follow_latest,
      onchange: event => {
        if (event.target.checked) s.follow_latest = true;
        else delete s.follow_latest;
      } });
    const follow = h("label", { class: "bq-check-label bq-follow", hidden: !followable(s.provider) },
      followInput, "Автообновление в рамках семейства");
    function subscriptionTimeout(before) {
      // подписочному CLI мало таймаута по умолчанию: и из каталога, и при вводе вручную
      if (subscription(s.provider) && !subscription(before) && !ownTimeout.has(s) && s.timeout_ms === STEP_TIMEOUT_MS) {
        s.timeout_ms = s.provider === "opencode-sub" ? OPENCODE_TIMEOUT_MS : SUBSCRIPTION_TIMEOUT_MS;
        drawTimeouts(form);
      }
    }
    function updateFollow() {
      followInput.checked = Boolean(s.follow_latest);
      follow.hidden = !followable(s.provider);
    }
    function applyManual() {
      const owner = provider.value.trim(), before = s.provider;
      if (s.provider !== owner) delete s.follow_latest;
      s.provider = owner;
      if (modelId.value.trim()) s.model = modelId.value.trim();
      else delete s.model;
      setModelTier(s, { id: s.model, owned_by: owner });
      subscriptionTimeout(before);
      updateFollow();
      pick.update();
    }
    const provider = h("input", { value: s.provider, placeholder: "gemini", "aria-label": "Поставщик",
      oninput: applyManual });
    const modelId = h("input", { value: s.model || "", placeholder: "Модель по умолчанию",
      "aria-label": "ID модели", oninput: applyManual });
    manualRows.push(box("bq-manual-step", h("b", {}, "Шаг " + (i + 1)),
      box("bq-fields", h("label", {}, "Поставщик", provider), h("label", {}, "ID модели", modelId)), follow));
    return row;
  }));
  form.manualSteps.replaceChildren(...manualRows);
  drawTimeouts(form);
}

function drawTimeouts(form) {
  const { rows, ownTimeout } = form;
  const video = form.draft === form.videoDraft;
  const agent = form.agent;
  const fields = form.draft.steps.map((s, i) => h("label", {}, agent ? "Таймаут, с" : "Шаг " + (i + 1),
    h("input", { type: "number", min: "0.2", step: "any", max: video ? "3600" : null,
      required: video, value: s.timeout_ms / 1000,
      "aria-label": "Таймаут шага " + (i + 1) + ", с",
      onchange: () => { if (!form.agent) form.restoreDeadline(); },
      oninput: e => {
        ownTimeout.add(s);
        s.timeout_ms = Math.round(e.target.valueAsNumber * 1000);
        form.drawTotal();
      } })));
  form.timeouts.replaceChildren(...(agent ? [] : fields));
  if (agent) fields.forEach((field, i) => rows.children[i].querySelector(".bq-step-time").replaceChildren(field));
  form.drawTotal();
}
