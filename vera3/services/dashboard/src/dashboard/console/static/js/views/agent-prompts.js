import { acceptedHistory } from "./prompt-history.js";
/** Версия привязана к паре проект/агент. Черновики остаются только в памяти окна. */
import { api, box, button, h, label, pending, select, sub } from "../kit.js";
import { codeRules, versionNotice } from "./prompt-versions.js";

const names = { vera:"Vera", sniffer:"Sniffer" };
const key = item => item.project + ":" + item.id;

export function promptRegistry(redraw) {
  const drafts = new Map(), rows = new Map();
  let filter = "", loading = false, error = "", unavailable = [], loaded = false;

  async function reload() {
    if (loading) return;
    loading = true;
    try {
      const data = await api("agents/prompts");
      if (!Array.isArray(data.items) || !Array.isArray(data.unavailable)) throw Error("Реестр промптов недоступен");
      unavailable = data.unavailable;
      for (const [id, row] of rows) if (!unavailable.includes(row.project) && !drafts.has(id)) rows.delete(id);
      for (const row of data.items) {
        const current = rows.get(key(row));
        if (!current || current.version <= row.version) rows.set(key(row), row);
      }
      loaded = true;
      error = "";
    } catch (err) {
      error = err.message;
    } finally {
      loading = false;
      redraw();
    }
  }

  function allRules() {
    const vera = [...rows.values()].filter(row => row.project === "vera");
    if (!vera.some(row => row.code_rules)) return null;
    const open = button("Правила в коде", () => pending(open, () =>
      codeRules("", Object.fromEntries(vera.map(row => [row.id, row.name]))), "Загрузка…"), "plain");
    return open;
  }

  function controls() {
    const scope = select([["", "Все проекты"], ...Object.entries(names)], filter);
    scope.dataset.value = filter;
    scope.setAttribute("aria-label", "Проект агентов");
    scope.onchange = event => { filter = event.target.value; redraw(); };
    const n = [...rows.values()].filter(row => !filter || row.project === filter).length;
    return h("div", {class:"toolbar", "data-key":"prompt-controls"}, scope,
      sub(loaded ? "Промпты Брокера · " + n : loading ? "Загрузка промптов…" : ""),
      button("Обновить промпты", reload, "plain", "refresh"),
      allRules(),
      error && sub(error), ...unavailable.map(id => sub("Недоступны промпты · " + (names[id] || id))));
  }

  function editor(project, id, caption = "Промпт агента") {
    const k = project + ":" + id;
    const row = rows.get(k);
    if (!row) return null;
    const draft = drafts.get(k);
    const field = h("textarea", {rows:8, required:true, value:draft?.text ?? row.prompt});
    const version = draft?.version ?? row.version;
    const message = h("small", {role:"status"});
    const conflict = version !== row.version;
    const disabled = !!error || unavailable.includes(project);
    const save = button("Сохранить промпт", async () => {
      if (save.disabled || !field.reportValidity()) return;
      save.disabled = field.disabled = discard.disabled = true;
      message.textContent = "Сохранение…";
      try {
        const result = await api("agents/prompts", {project, id, prompt:field.value, expected_version:version});
        if (key(result) !== k) throw Error("Не удалось подтвердить сохранение");
        if (result.version <= version) throw Error("Новая версия не подтверждена. Обновите промпты.");
        drafts.delete(k);
        rows.set(k, result);
        redraw();
      } catch (err) {
        message.textContent = err.message;
        save.disabled = field.disabled = discard.disabled = false;
      }
    }, "primary");
    save.disabled = disabled || conflict || !draft;
    field.oninput = () => {
      drafts.set(k, {text:field.value, version});
      save.disabled = disabled || conflict || !field.value.trim() || field.value === row.prompt;
    };
    const discard = button("Вернуть актуальный текст", () => {
      drafts.delete(k);
      if (conflict) redraw();
      else {
        field.value = row.prompt;
        save.disabled = true;
        message.textContent = "";
      }
    }, "plain");
    return h("div", {class:"stack", "data-key":"prompt:" + k,
      "data-local":JSON.stringify([k, row.version, row.template_state, conflict, disabled])},
      sub([names[project], row.workflow, "Версия " + row.version].filter(Boolean).join(" · ")),
      project === "vera" && id === "embedding" && sub("Брокер получает задание агента. Модель поиска получает только исходные тексты без промпта."),
      (project === "vera" && id === "media_transcribe") && sub("При расшифровке речи Брокер получает задание агента. Модель распознавания получает только исходное аудио без промпта."),
      row.fields?.length > 0 && sub("Обязательные переменные · " + row.fields.map(name => "{" + name + "}").join(", ")),
      disabled && sub("Связь потеряна. Показана последняя загруженная версия."),
      project === "vera" && versionNotice("tool", row, {name:row.name, disabled, saved:reload}),
      conflict && label("Действующая версия", h("textarea", {rows:5, readOnly:true, value:row.prompt})),
      conflict && sub("Версия изменилась. Скопируйте нужные правки перед возвратом к актуальному тексту."),
      label(conflict ? "Ваш черновик" : caption, field),
      box("toolbar", save, discard, acceptedHistory(["tool:"+project+":"+id])), message);
  }

  reload();
  return {controls, editor, entries:() => [...rows.values()],
    visible: project => !filter || filter === project,
    reset: () => { if (filter) { filter = ""; redraw(); } }};
}
