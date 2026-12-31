/** Портреты агентов: один каталог имён и ролей и один рисунок для карты Офиса, карты связей и панелей. */
import { h } from "./dom.js";
import { bot, familyOf, isBot, silhouette } from "./faces.js";

/** Постоянный id роли → имя и роль. Свой портрет есть у DOT и Duet, у остальных лицо даёт модель. */
export const AGENTS = {
  editor:{name:"Адвокат",role:"Переводит тексты Веры с технического языка на простой"},
  dispatcher:{name:"Диспетчер", role:"Разбирает входящие и раздаёт работу"},
  pm:{name:"Координация", role:"Готовит задания и координирует исполнителей"},
  developer:{name:"Разработчики", role:"Выполняют задачи разработки"},
  otk:{name:"ОТК", role:"Проверяет результаты перед приёмкой"},
  finance:{name:"Финансист", role:"Разбирает финансовые операции"},
  vera:{name:"Вера", role:"Хранит память и источники"},
  watch:{name:"Сторож", role:"Следит за сроками и проблемными карточками"},
  duet:{portrait:"mentor", name:"Дуэт", role:"Сессии Дуэта"},
  dot:{portrait:"stik", name:"Дот", role:"Сессии Дота"},
  secretary:{name:"Секретарь", role:"Разбирает входящие и готовит ответы"},
  translator:{name:"Переводчик", role:"Переводит тексты"},
  transcriber:{name:"Расшифровщик", role:"Распознаёт речь и изображения"},
  investigator:{name:"Сыщик-поисковик", role:"Ищет сведения и связи"},
  analyst:{name:"Аналитик Студии", role:"Выполняет аналитические задачи"},
  sniffer:{name:"SnifferBot", role:"Ищет объявления"},
};
const OWN = {dot:"dot", duet:"duet", "claude-duet":"duet"};
/** У сессий DOT и Duet лицо своё при любой модели. */
export const ownFace = agent => OWN[agent] ?? null;

const models = new Map();
const sessionOf = ({agent, session}) => JSON.stringify([agent, session]);
/** Модели сессий называет реестр. Журнал и Гант их не хранят и берут отсюда; о незнакомой сессии ответ null. */
export function learnModels(seen) {
  for (const {actor, model} of seen) if (actor.session && model) models.set(sessionOf(actor), model);
}
export const modelOf = actor => models.get(sessionOf(actor)) ?? null;

const loaded = new Map();
const picture = src => h("img", {src, alt:"", draggable:false});

const PENDING = null, MISSING = "";

/** Файл запрашивается один раз за жизнь страницы. Пока он в пути, виден силуэт; буквы появляются, только если файла нет. */
function request(portrait) {
  const src = `library/avatars/${portrait}-128.webp`;
  loaded.set(portrait, PENDING);
  const settle = (value, content) => {
    loaded.set(portrait, value);
    for (const node of document.querySelectorAll(`[data-portrait="${portrait}"]`)) node.replaceChildren(content(node));
  };
  const probe = new Image();
  probe.onload = () => settle(src, () => picture(src));
  probe.onerror = () => settle(MISSING, node => node.dataset.letters);
  probe.src = src;
}

/** Программа — бот, DOT и Duet — свои лица, остальные — лицо семейства модели, без модели — силуэт.
 * Имя стоит рядом, поэтому сам портрет от чтения с экрана скрыт. */
export function avatar(id, model) {
  if (isBot(id)) return h("span", {class:"portrait", "aria-hidden":"true", "data-maker":"bot"}, bot(id));
  const own = AGENTS[id]?.portrait, family = own ? null : familyOf(model), portrait = own ?? (family && "face-" + family.id);
  if (portrait && !loaded.has(portrait)) request(portrait);
  const src = portrait && loaded.get(portrait), letters = (own ? AGENTS[id].name : family?.name)?.slice(0, 2);
  return h("span", {class:"portrait", "aria-hidden":"true", "data-portrait":portrait, "data-letters":letters, "data-maker":own ? "own" : family?.maker ?? "none"},
    src ? picture(src) : src === MISSING ? letters : silhouette());
}


// Портрет должности остаётся тем же при смене модели. Имена файлов задаёт библиотека Пульта.
const STAFF = {
  editor:"proofreader", secretary:"desk_secretary", translator:"translator", transcriber:"call_reviewer",
  investigator:"lead_scout", pm:"manager_assistant", developer:"automation", otk:"reviewer",
  finance:"accountant", analyst:"analyst", dispatcher:"mail_sorter", watch:"screener",
};

export function roleAvatar(id, model) {
  if (!Object.hasOwn(STAFF,id)) return avatar(id,model);
  const portrait=STAFF[id], letters=AGENTS[id].name.slice(0,2);
  if (!loaded.has(portrait)) request(portrait);
  const src=loaded.get(portrait);
  return h("span",{class:"portrait","aria-hidden":"true","data-maker":"own","data-portrait":portrait,
    "data-letters":letters},src ? picture(src) : letters);
}
