/** Telegram verification values live only in the current form. */
import { box, button, h, label } from "../kit.js";
import { api } from "../api.js";
import { at, heading, list, note, table } from "./sniffer-kit.js";

const ERRORS = {
  invalid_input: "Проверьте введённые данные.",
  start_failed: "Не удалось запросить код в Telegram. Проверьте подключение и номер.",
  verify_failed: "Telegram не подтвердил вход. Проверьте данные или запросите новый код.",
};

export function sessionPanel(data, updated, compact = false) {
  const rows = list(data.sessions);
  const action = box("sn-session");
  if (!data.can_reauth) {
    action.append(note("Переавторизация Telegram пока недоступна."));
  } else {
    show("phone");
  }

  function show(step, flowId, error = "") {
    const code = step === "code";
    const password = step === "password";
    const first = step === "phone";
    const field = h("input", {
      type: password ? "password" : first ? "tel" : "text",
      inputMode: password ? undefined : first ? "tel" : "numeric",
      autocomplete: code ? "one-time-code" : "off",
      placeholder: first ? "Номер из настроек Sniffer" : undefined,
      maxLength: first ? 16 : code ? 10 : 256,
      required: !first,
    });
    const message = note(error, error ? "sn-error" : "");
    message.setAttribute("role", "status");
    const submit = h("button", { type: "submit", class: "plain" }, first ? "Получить код" : "Подтвердить");
    const form = h("form", { class: "sn-form", onsubmit: send },
      label(password ? "Пароль Telegram (2FA)" : code ? "Код из Telegram" : "Номер телефона", field),
      box("sn-buttons", submit, !first ? button("Начать заново", () => show("phone"), "plain") : null), message);
    action.replaceChildren(form);
    if (!first && action.isConnected) field.focus();

    async function send(event) {
      event.preventDefault();
      if (submit.disabled) return;
      submit.disabled = true;
      const value = password ? field.value : field.value.trim();
      field.value = "";
      message.textContent = first ? "Запрашиваем код…" : "Проверяем данные…";
      try {
        const result = await (first ? api.snifferSessionStart(value)
          : api.snifferSessionVerify(flowId, code ? value : undefined, password ? value : undefined));
        if (!form.isConnected) return;
        if (result.status === "saved") {
          action.replaceChildren(note("Сессия Telegram обновлена."));
          updated("Сессия Telegram обновлена.");
        } else if (result.status === "code_required" && result.flow_id) {
          show("code", result.flow_id);
        } else if (result.status === "password_required" && result.flow_id) {
          show("password", result.flow_id);
        } else {
          show(step, flowId, ERRORS[result.error_code] ?? "Сессия пока не обновлена.");
        }
      } catch {
        if (form.isConnected) {
          message.textContent = "Не удалось подтвердить результат. Проверьте состояние сессии перед повтором.";
          message.classList.add("sn-error");
        }
      } finally {
        submit.disabled = false;
      }
    }
  }

  if (compact) {
    const summary = box("sn-sessions", ...rows.map(row => box("sn-strip",
      h("strong", {}, row.phone || "Telegram"),
      h("span", {}, row.is_active ? "Активна" : "Не активна"),
      row.last_ok_at && note("Подтверждена · " + at(row.last_ok_at)),
      row.last_error && note([at(row.last_error_at), row.last_error].join(" · "), "sn-error"))));
    if (!rows.length) summary.append(note("Нет подключённых сессий Telegram."));
    return [summary, action];
  }
  return [heading("Сессия Telegram", table("Сессия Telegram", ["Номер", "Состояние", "Подтверждена", "Ошибка", "Когда"],
    rows, row => [row.phone, row.is_active ? "Активна" : "Не активна", at(row.last_ok_at), row.last_error, at(row.last_error_at)])),
    heading("Переавторизация", action)];
}
