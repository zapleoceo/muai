/** Хаб MCP: сохранить коннектор и сразу его проверить; стереть ключ отдельным действием. */
import { api, button, form, modal, sub, toast } from "../kit.js";
import { invalidate } from "../store.js";

const needsSetup = row => ["off", "no_secret"].includes(row.state);

function verdict(row) {
  if (!row.enabled) return ["Сохранено. Коннектор выключен: включите его, чтобы проверить.", "info"];
  if (row.state === "ok") return ["Сохранено. Коннектор работает.", "success"];
  if (row.state === "no_secret") return [`Сохранено. ${row.login ? "Теперь войдите через браузер" : "Нужен ключ"}.`, "info"];
  return [`Сохранено, но не работает: ${row.error || "нет ответа"}.`, "error"];
}

/** Ключ уже сохранён, когда идёт проверка: её сбой не выдаётся за сбой сохранения. */
export async function saveAndCheck(body) {
  await api("vera/hub/upstream", body);
  invalidate();
  const read = async () => {
    const data = await api("vera/hub/admin");
    return {data, row: data.upstreams.find(u => u.project === body.project && u.slug === body.slug)};
  };
  let now = {};
  try {
    now = await read();
    if (now.row.enabled && !needsSetup(now.row)) {
      await api("hub/check", {project: body.project, slug: body.slug});
      now = await read();
    }
    const [text, tone] = verdict(now.row);
    return {...now, text, tone};
  } catch (error) {
    return {...now, text: `Сохранено, но проверить не удалось: ${error.message}`, tone: "error"};
  }
}

export function forgetButton(item, done) {
  const word = item.login ? "Забыть вход" : "Удалить ключ";
  return button(word, () => modal(`${word}?`, form(word, async close => {
    await api("vera/hub/upstream/forget", {id: item.id});
    invalidate();
    if (close()) toast(item.login ? "Вход забыт" : "Ключ удалён");
    await done();
  }, sub(`«${item.title || item.slug}» перестанет работать, пока вы не ${item.login ? "войдёте" : "введёте ключ"} заново. Другие настройки останутся.`))), "plain");
}
