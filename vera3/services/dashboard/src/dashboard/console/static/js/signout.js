/** Выход из пульта: поток этой вкладки закрыт сразу, другие вкладки узнают через BroadcastChannel. */
import { api } from "./api.js";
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

export async function signOut() {
  stopLive();
  try {
    await api.logout();
  } finally {
    if (typeof BroadcastChannel === "function") new BroadcastChannel(CHANNEL).postMessage("signed-out");
    location.reload();
  }
}
