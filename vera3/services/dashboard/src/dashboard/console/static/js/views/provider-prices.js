/** Broker price table («Прайс»): owner-set prices that billing reads; every save is audited. */
import { api, box, button, h, number } from "../../studio/ui.js";

const base = "studio/broker/prices";
const units = {usd_per_second: "$ за секунду видео"};

export function providerPrices() {
  const status = h("div", {class:"bl-status", role:"status", "aria-live":"polite"});
  const list = box("pk-list");
  const root = box("pk-prices", h("h3", {}, "Прайс"),
    h("small", {}, "По этим ценам Брокер считает расход провайдеров без своего счётчика. Пока цена не задана, задачи выполняются, а их стоимость помечается как неизвестная и досчитывается после сохранения цены."),
    status, list);

  function say(text, error=false) {
    status.textContent = text;
    status.classList.toggle("bl-error", error);
  }
  function row(p) {
    const price = h("input", {type:"number", min:"0", step:"any", inputMode:"decimal",
      placeholder:"Цена не задана", value:p.usd_per_unit ?? "", "aria-label":"Цена " + p.model + " " + p.variant});
    const source = h("input", {maxLength:2000, value:p.source, "aria-label":"Источник"});
    const note = h("input", {maxLength:500, value:p.note, "aria-label":"Заметка"});
    const when = h("input", {type:"date", value:p.effective_date || "", "aria-label":"Действует с"});
    const save = button("Сохранить", async () => {
      const value = price.value === "" ? null : price.valueAsNumber;
      const body = {version:p.version};
      if (value !== p.usd_per_unit) body.usd_per_unit = value;
      if (source.value !== p.source) body.source = source.value;
      if (note.value !== p.note) body.note = note.value;
      if ((when.value || null) !== p.effective_date) body.effective_date = when.value || null;
      if (Object.keys(body).length === 1) return say("Изменений нет");
      if ("usd_per_unit" in body && value === null) {
        if (!window.confirm("Снять цену? Новые задачи будут с неизвестной стоимостью.")) return;
        body.confirm_clear = true;
      }
      save.disabled = true; say("Сохраняем…");
      try {
        const saved = await api(base + "/" + [p.provider, p.model, p.variant].map(encodeURIComponent).join("/"), body);
        card.replaceWith(row(saved));
        say("Цена сохранена" + (saved.settled_jobs ? " · досчитано задач: " + number(saved.settled_jobs) : ""));
      } catch (err) { say(err.message, true); save.disabled = false; }
    }, "bl-save", "check");
    const card = box("pk-card",
      box("bl-row", h("b", {}, p.provider + " · " + p.model + " · " + p.variant),
        h("span", {class:"pk-state " + (p.usd_per_unit == null ? "pk-warn" : "pk-ok")},
          p.usd_per_unit == null ? "цена не задана" : "$" + p.usd_per_unit + " · " + (units[p.unit] || p.unit))),
      h("form", {class:"bl-sheet pk-price", onsubmit:e => { e.preventDefault(); save.click(); }},
        box("bl-fields",
          h("label", {}, units[p.unit] || p.unit, price),
          h("label", {}, "Действует с", when),
          h("label", {}, "Заметка", note)),
        h("label", {}, "Источник цены", source),
        box("bl-actions", save)));
    return card;
  }
  async function load() {
    say("Загружаем прайс…");
    try {
      const rows = await api(base);
      list.replaceChildren(...rows.map(row));
      say(rows.length ? "" : "Цен пока нет");
    } catch (err) { say(err.message, true); }
  }
  load();
  return {node: root, load};
}
