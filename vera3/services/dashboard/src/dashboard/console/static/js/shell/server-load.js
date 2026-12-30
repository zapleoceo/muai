/** Метрики хоста приходят независимо от потока задач. */
import { api, h } from "../kit.js";

const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });
const clock = new Intl.DateTimeFormat("ru-RU", { timeStyle: "medium" });
const gib = bytes => number.format(bytes / 2 ** 30);
function speed(bytes) {
  const level = bytes >= 2 ** 20 ? 2 : bytes >= 1024 ? 1 : 0;
  return number.format(bytes / 1024 ** level) + " " + ["Б/с", "КиБ/с", "МиБ/с"][level];
}

function capacity(label, used, total, detail) {
  const percent = Math.round(100 * used / total);
  return h("div", {},
    h("div", {}, label, h("strong", {}, percent + "%")),
    h("progress", { value: percent, max: 100, "aria-label": label }),
    h("small", {}, gib(used) + " из " + gib(total) + " ГиБ"),
    detail);
}

function metrics(c) {
  const cores = c.cores.map((value, i) =>
    h("span", {}, "№" + (i + 1), h("b", {}, Math.round(value) + "%"),
      h("progress", { value, max: 100, "aria-label": "Ядро " + (i + 1) })));
  return [
    h("div", {}, "Процессор по ядрам", h("div", { class: "load-cores" }, ...cores)),
    capacity("Память", c.ram_used, c.ram_total, h("small", {}, "Доступно " + gib(c.ram_total - c.ram_used) + " ГиБ")),
    capacity("Диск", c.disk_used, c.disk_total, h("small", {}, "Чтение " + speed(c.read_bps) + " · запись " + speed(c.write_bps))),
    h("div", {}, "Сеть",
      h("div", {}, "↓ Вход", h("strong", {}, speed(c.rx_bps))),
      h("div", {}, "↑ Выход", h("strong", {}, speed(c.tx_bps)))),
  ];
}

export function serverLoad(visible) {
  const time = h("small");
  const data = h("div", { class: "load-data" });
  const root = h("section", { class: "server-load", hidden: true, "aria-label": "Нагрузка сервера" },
    h("header", {}, h("h2", {}, "Нагрузка сервера"), time), data);
  let loading = false;

  async function refresh() {
    if (loading || !visible()) return;
    loading = true;
    try {
      const result = await api("server-load", undefined, { ms: 5000 });
      root.hidden = !result.enabled;
      data.replaceChildren(...(result.counters ? metrics(result.counters) : []));
      time.textContent = result.counters ? "На " + clock.format(result.measured_at * 1000) : "Нет свежих данных";
    } catch {
      data.replaceChildren();
      time.textContent = "Нет связи";
    } finally {
      loading = false;
    }
  }
  setInterval(refresh, 10000);
  return { root, refresh };
}
