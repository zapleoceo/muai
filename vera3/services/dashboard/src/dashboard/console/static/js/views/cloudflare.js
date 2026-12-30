/** Подключение Cloudflare: токен уходит только на сервер, обратно приходит лишь статус. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { preserve } from "../preserve.js";
import { when } from "../format.js";

const NEED = "Нужен токен с правом Account Analytics: Read. Пульт проверит его у Cloudflare и сохранит "
  + "на сервере зашифрованным; показать его обратно нельзя.";

function tokenForm(label, done) {
  const input = h("input", { type: "password", autocomplete: "off", spellcheck: false, required: true,
    maxLength: 200, "aria-label": "Токен Cloudflare", placeholder: "Токен Cloudflare" });
  const button = h("button", { type: "submit", class: "primary" }, label);
  const error = h("span", { class: "error", role: "alert" });
  const form = h("form", { class: "form", "data-cloudflare": "connect" },
    h("label", { class: "field" }, h("span", { class: "faint" }, "Токен Cloudflare"), input), button, error);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    error.textContent = "";
    const token = input.value;
    input.value = "";
    try {
      done(await api.cloudflareConnect(token));
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      button.disabled = false;
    }
  });
  return form;
}

function body(state, render, onChange) {
  const changed = (next) => { render(next); onChange?.(next); };
  if (state.source === "console") {
    const error = h("p", { class: "error", role: "alert" });
    const off = h("button", { type: "button", class: "plain danger", onclick: async () => {
      off.disabled = true;
      error.textContent = "";
      try {
        changed(await api.cloudflareDisconnect());
      } catch (failure) {
        error.textContent = failure.message;
        off.disabled = false;
      }
    } }, state.server_fallback ? "Убрать токен пульта" : "Отключить");
    return [h("p", {}, `Cloudflare подключён, токен проверен ${when(state.verified_at)}.`),
      state.server_fallback
        ? h("p", { class: "faint" }, "Если убрать токен пульта, снова заработает токен из настроек сервера.")
        : null,
      h("div", { class: "toolbar" }, off), error];
  }
  if (state.source === "server") {
    return [h("p", {}, "Cloudflare подключён токеном из настроек сервера."),
      h("p", { class: "faint" }, "Новый токен здесь заменит его."), tokenForm("Заменить", changed)];
  }
  return [h("p", { class: "faint" }, NEED), tokenForm("Подключить", changed)];
}

/** Секция «Cloudflare»; onChange — после подключения или отключения, onState — о каждом прочитанном состоянии. */
export function cloudflareSection(onChange, onState) {
  const section = h("section", { class: "stack", "data-section": "cloudflare" });
  let version = 0;
  function render(state) {
    version++;
    section.replaceChildren(...body(state, render, onChange).filter(Boolean));
    onState(state);
  }
  section.refresh = async ({ keepInput } = {}) => {
    const current = ++version;
    const busy = () => section.querySelector("button:disabled") ||
      (keepInput && (section.querySelector("input")?.value || section.querySelector("input:focus")));
    if (busy()) return;
    try {
      const state = await api.cloudflare();
      if (version === current && !busy()) (keepInput ? preserve(section, () => render(state)) : render(state));
    } catch (failure) {
      if (version !== current) return;
      section.querySelector(":scope > .error")?.remove();
      section.append(h("p", { class: "error" }, failure.message));
      onState(null);
    }
  };
  section.refresh();
  return section;
}
