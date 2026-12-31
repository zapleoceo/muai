/** Студия → Агенты → Разработка: модели, срок, порог остатка и промт серверных разработчиков. Черновик живёт до сохранения. */
import { api, box, button, h, pending, sub, toast } from "../kit.js";
import { modelList } from "./server-developer-models.js";
import { developerPrompt } from "./server-developer-rules.js";

const PATH = "agents/developers";

function screen(data, reload) {
  const status = h("small", {role:"status"});
  const [low, high] = data.wall_range;
  const was = Math.max(...data.items.map(item => item.wall_timeout_s)) / 60;
  const wall = h("input", {type:"number", min:Math.ceil(low / 60), max:high / 60, step:"any", required:true,
    value:was, oninput:changed});
  const reserve = h("input", {type:"number", min:0, max:99, step:"any", required:true,
    value:data.reserve.percent, oninput:changed});
  const lists = data.items.map(item => modelList(item, changed));
  const prompt = developerPrompt(data, changed);
  const moved = () => Number(wall.value) !== was;
  const reserved = () => Number(reserve.value) !== data.reserve.percent;
  const dirty = () => moved() || reserved() || lists.some(list => list.dirty()) || prompt.parts.some(part => part.dirty());
  const save = button("Сохранить", () => {
    if (!wall.reportValidity() || !reserve.reportValidity() || !lists.every(list => list.valid())) return;
    pending(save, async () => {
      status.textContent = "";
      try {
        for (const list of lists.filter(one => moved() || one.dirty())) {
          list.saved(await api(PATH, {...list.value(), wall_timeout_s:Math.round(wall.value * 60)}));
        }
        if (reserved()) {
          const percent = Number(reserve.value);
          const {version} = await api(`${PATH}/reserve`, {percent, expected_version:data.reserve.version});
          data.reserve = {percent, version};
        }
        for (const part of prompt.parts.filter(one => one.dirty())) await part.save();
        toast("Сохранено. Действует со следующего запуска.", "success");
        await reload();
      } catch (err) { status.textContent = err.message; }
    }, "Сохранение…");
  }, "primary");
  function changed() {
    status.textContent = "";
    save.disabled = !dirty() || !prompt.valid();
  }
  save.disabled = true;
  return {dirty, root:box("stack",
    h("section", {"aria-label":"Модели"},
      box("sd-head", h("h3", {}, "Модели"), sub("Запусков сразу")),
      !data.models_known && sub("Брокер не ответил. Показаны только уже выбранные модели."),
      ...lists.map(list => list.root)),
    h("label", {class:"sd-time"}, h("span", {}, "Срок одного запуска, минут"), wall),
    h("label", {class:"sd-time"}, h("span", {}, "Не запускать при остатке меньше, %"), reserve),
    prompt.root, box("toolbar", save), status)};
}

export function serverDevelopers() {
  const root = h("section", {class:"stack sd-panel", "aria-label":"Разработка"});
  const body = root.appendChild(box("stack"));
  let loading = null, shown = null;
  /** Перечитать настройки; keep — не трогать несохранённый ввод. */
  function read(keep) {
    if (!shown) body.replaceChildren(sub("Загрузка…"));
    loading = api(PATH).then(data => {
      if (keep && shown?.dirty()) return;
      shown = data.items.length ? screen(data, () => read(false)) : {dirty:() => false, root:sub("На сервере нет разработчиков.")};
      body.replaceChildren(shown.root);
    }).catch(err => {
      if (!shown) body.replaceChildren(sub(err.message), button("Повторить", refresh, "plain", "refresh"));
      else toast(err.message, "error");
    }).finally(() => { loading = null; });
    return loading;
  }
  const refresh = () => loading || shown?.dirty() ? loading : read(true);
  return {root, refresh};
}
