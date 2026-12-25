/** Код приходит во фрагменте адреса: фрагмент не уходит на сервер и не попадает в логи. */
import { returnCard } from "./return-card.js";

const code = new URLSearchParams(location.hash.slice(1)).get("code");
history.replaceState(null, "", location.pathname);

async function enter() {
  if (!code) return false;
  const response = await fetch("callback", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code }),
    signal: AbortSignal.timeout(30000),
  });
  return response.ok;
}

if (await enter().catch(() => false)) {
  location.replace("../" + returnCard());
} else {
  document.getElementById("status").textContent = "Вход не подтверждён или устарел.";
  document.getElementById("retry").hidden = false;
}
