/** Выход из пульта: поток этой вкладки закрыт сразу, другие вкладки узнают через BroadcastChannel. */
import { api } from "./api.js";
import { button, dialogSheet, h, pending } from "./kit.js";
import { stopLive } from "./live.js";

const CHANNEL = "console-session";

/** Подписка в каждой вкладке: чужой выход закрывает поток здесь и перезагружает страницу на вход. */
export function watchSignOut() {
  if (typeof BroadcastChannel !== "function") return;
  new BroadcastChannel(CHANNEL).addEventListener("message", (event) => {
    if (event.data !== "signed-out") return;
    stopLive();
    location.reload();
  });
}

function leave() {
  if (typeof BroadcastChannel === "function") new BroadcastChannel(CHANNEL).postMessage("signed-out");
  location.reload();
}

/** «Выйти везде»: сначала подтверждение. При сбое окно остаётся и говорит, что входы не закрыты. */
export function signOutEverywhere() {
  const error = h("p", { class: "error", role: "alert" });
  const yes = button("Выйти везде", () => pending(yes, async () => {
    error.textContent = "";
    try {
      await api.logoutAll();
    } catch (problem) {
      error.textContent = problem.message;
      return;
    }
    stopLive();
    leave();
  }, "Закрываем…"), "primary");
  const body = dialogSheet("Выйти везде?", h("form", { class: "stack", onsubmit: (e) => e.preventDefault() },
    h("p", {}, "Закроются все входы в Пульт и на сайт дашборда, на всех устройствах и в этом браузере тоже."),
    h("p", {}, "Потом нужно будет войти заново через Telegram. Агенты продолжат работать."), error,
    h("div", { class: "end" }, button("Отмена", () => body.closest("dialog").close(), "plain"), yes)));
}

export async function signOut() {
  stopLive();
  try {
    await api.logout();
  } finally {
    leave();
  }
}
