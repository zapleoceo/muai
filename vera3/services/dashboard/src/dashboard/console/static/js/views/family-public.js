import { box, button, h, input, sub, tool } from "../kit.js";
import { createFamilyGraph } from "./family-graph.js";

const root = document.getElementById("family-public");
const preview = root.dataset.preview === "1";
const here = new URL(location.href);
const publicLink = new URL("./family-tree", here);
const dataLink = new URL(here.pathname + "/data", here);
const status = h("p", { role: "status" }, "Загружаем семейное дерево…");
const search = input("Имя или место", { type: "search", "aria-label": "Поиск по семье" });
const results = box("ft-search-results");
const graphRoot = box("ft-diagram");
const profile = h("aside", { class: "ft-profile", "aria-label": "Карточка человека", hidden: true });
const sharing = box("ft-sharing");
const check = h("input", { type: "checkbox" });
const shareStatus = h("p", { role: "status" });
const confirm = button("Открыть публичную ссылку", () => changeSharing(true));
const close = button("Закрыть публичную ссылку", () => changeSharing(false));
let people = [], relations = [], sources = new Map(), selected, graph, lastTree, sequence = 0, reviewed, shareEnabled;

function personPhoto(person) {
  return person.photos[0]
    ? h("img", { class: "ft-portrait", src: person.photos[0], loading: "lazy", alt: "Портрет: " + person.name })
    : h("span", { class: "ft-initials", "aria-hidden": "true" },
      person.name.trim().split(/\s+/).slice(0, 2).map(value => value[0]).join("").toUpperCase());
}

function gallery(person) {
  if (!person.photos.length) return null;
  return h("details", { class: "ft-photo-gallery", open: person.photos.length > 1 },
    h("summary", {}, "Фотографии (" + person.photos.length + ")"),
    box("ft-photo-grid", ...person.photos.map((photo, index) => h("img", {
      src: photo, loading: "lazy", alt: "Фотография " + (index + 1) + ": " + person.name
    }))));
}

function sourceLinks(row) {
  return (row.source_ids || []).flatMap(id => {
    const source = sources.get(id);
    if (!source) return [];
    return [h("a", { href: source.url, target: "_blank", rel: "noopener noreferrer" }, source.title || source.url)];
  });
}

function evidence(row) {
  return box("ft-facts",
    row.confidence && h("span", { class: "ft-confidence" }, "Достоверность · " + row.confidence),
    row.notes && box("ft-copy", row.notes),
    ...sourceLinks(row));
}

function selectPerson(id, { scroll = false } = {}) {
  const person = people.find(row => row.id === id);
  if (!person) return;
  selected = id;
  graph?.select(id, { reveal: true });
  const details = [["Рождение", person.birth], ["Смерть", person.death], ["Место", person.place],
    ["Пол", { male: "Мужской", female: "Женский" }[person.gender]]].filter(([, value]) => value);
  const links = relations.flatMap(edge => {
    const outgoing = edge.from_id === id;
    if (!outgoing && edge.to_id !== id) return [];
    const relative = people.find(row => row.id === (outgoing ? edge.to_id : edge.from_id));
    if (!relative) return [];
    const kind = edge.kind === "parent" ? (outgoing ? "Ребёнок" : "Родитель") :
      { spouse: "Супруг(а)", partner: "Партнёр", sibling: "Брат / сестра" }[edge.kind] || "Другая связь";
    return [box("ft-record", button(kind + " · " + relative.name, () => selectPerson(relative.id)), evidence(edge))];
  });
  profile.hidden = false;
  profile.replaceChildren(box("ft-identity", personPhoto(person), h("h2", {}, person.name)),
    details.length ? h("dl", { class: "ft-details" }, ...details.map(([name, value]) =>
      box("ft-detail", h("dt", {}, name), h("dd", {}, value)))) : null,
    person.photo_unavailable ? sub("Портрет недоступен в публичном виде.") : gallery(person),
    evidence(person), links.length ? h("h3", {}, "Родственные связи") : null, ...links);
  if (scroll && root.clientWidth < 760) profile.scrollIntoView({ block: "nearest" });
}

function renderSearch() {
  const term = search.value.trim().toLocaleLowerCase("ru-RU");
  const matches = term ? people.filter(p => (p.name + " " + p.place).toLocaleLowerCase("ru-RU").includes(term)) : [];
  results.replaceChildren(...matches.slice(0, 50).map(p => button(p.name, () => {
    search.value = "";
    renderSearch();
    selectPerson(p.id, { scroll: true });
  })));
  if (term && !matches.length) results.append(sub("Совпадений нет"));
}

function render(tree) {
  const key = JSON.stringify(tree);
  if (lastTree === key) return;
  lastTree = key;
  ({ people, relations } = tree);
  sources = new Map(tree.sources.map(row => [row.id, row]));
  if (!people.some(row => row.id === selected)) selected = people[0]?.id;
  graph?.dispose();
  graph = null;
  profile.hidden = true;
  profile.replaceChildren();
  graphRoot.replaceChildren();
  if (selected) {
    graph = createFamilyGraph({
      people, relations, selectedId: selected, overview: people.length > 12, portrait: personPhoto,
      onPick: id => selectPerson(id, { scroll: true })
    });
    graphRoot.append(graph.element);
    selectPerson(selected);
  }
  renderSearch();
}

async function refresh() {
  const mine = ++sequence;
  try {
    const response = await fetch(dataLink, { cache: "no-store", credentials: preview ? "same-origin" : "omit",
      signal: AbortSignal.timeout(25000) });
    if (!response.ok) throw Error("unavailable");
    const payload = await response.json();
    if (mine !== sequence) return;
    const tree = preview ? payload.tree : payload;
    if (preview) {
      if (reviewed !== payload.review) check.checked = false;
      reviewed = payload.review;
      shareEnabled = payload.enabled;
      shareStatus.textContent = payload.enabled ? "Публичная ссылка открыта" : "Публичная ссылка закрыта";
      close.disabled = !payload.enabled;
      confirm.disabled = payload.enabled || !check.checked;
    }
    render(tree);
    status.textContent = "Только просмотр · людей " + people.length + " · связей " + relations.length;
  } catch {
    if (mine !== sequence) return;
    status.textContent = "Дерево недоступно.";
    reviewed = undefined;
    check.checked = false;
    confirm.disabled = true;
    render({ people: [], relations: [], sources: [] });
  }
}

async function changeSharing(enabled) {
  if (!preview || (enabled && (!check.checked || !reviewed))) return;
  confirm.disabled = close.disabled = true;
  try {
    const response = await fetch(new URL("./api/family-public", here), {
      method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled, confirmed: check.checked, review: reviewed || "" }),
      signal: AbortSignal.timeout(30000)
    });
    if (!response.ok) throw Error("unavailable");
    check.checked = false;
    await refresh();
  } catch (error) {
    await refresh();
    shareStatus.textContent = error.name === "TimeoutError" ? "Ответа нет. Действие могло выполниться, проверьте доступ"
      : "Не удалось изменить доступ. Проверьте актуальный вид ещё раз.";
  }
}

search.oninput = renderSearch;
check.onchange = () => { confirm.disabled = shareEnabled || !check.checked || !reviewed; };
if (preview) {
  close.disabled = confirm.disabled = true;
  sharing.append(h("h2", {}, "Проверка публичного вида"), shareStatus,
    h("a", { href: publicLink.href, target: "_blank", rel: "noopener" }, publicLink.href),
    h("label", {}, check, " Я проверил фотографии и сведения. Любой человек сможет увидеть их без входа."),
    box("ft-row", confirm, close));
}
root.replaceChildren(box("ft-toolbar", box("ft-heading", h("h1", {}, "Семейное дерево"), status),
  search, tool("Обновить дерево", "refresh", refresh)), results,
  ...(preview ? [sharing] : []), box("ft-split", graphRoot, profile));
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 30_000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });
