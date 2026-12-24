/** Портреты агентов: один каталог имён и ролей и один рисунок для карты Офиса, карты связей и панелей. */
import { h } from "./dom.js";
import { bot, familyOf, isBot, silhouette } from "./faces.js";

/** Постоянный id роли → имя и роль. Свой портрет есть у DOT и Duet, у остальных лицо даёт модель. */
export const AGENTS = {
  dispatcher:{name:"Диспетчер", role:"Разбирает входящие и раздаёт работу"},
  pm:{name:"Координация", role:"Готовит задания и координирует исполнителей"},
  developer:{name:"Разработчики", role:"Выполняют задачи разработки"},
  otk:{name:"ОТК", role:"Проверяет результаты перед приёмкой"},
  finance:{name:"Финансист", role:"Разбирает финансовые операции"},
  vera:{name:"Вера", role:"Хранит память и источники"},
  watch:{name:"Сторож", role:"Следит за сроками и проблемными карточками"},
  duet:{portrait:"mentor", name:"Duet", role:"Сессии Claude Duet"},
  dot:{portrait:"stik", name:"DOT", role:"Сессии DOT"},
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

const loaded = new Map();
const picture = src => h("img", {src, alt:"", draggable:false});

/** Файл запрашивается один раз за жизнь страницы. Пока его нет, виден запасной портрет. */
function request(portrait) {
  const src = `library/avatars/${portrait}-128.webp`;
  loaded.set(portrait, null);
  const probe = new Image();
  probe.onload = () => {
    loaded.set(portrait, src);
    for (const node of document.querySelectorAll(`[data-portrait="${portrait}"]`)) node.replaceChildren(picture(src));
  };
  probe.src = src;
}

/** Программа — бот, DOT и Duet — свои лица, остальные — лицо семейства модели, без модели — силуэт.
 * Имя стоит рядом, поэтому сам портрет от чтения с экрана скрыт. */
export function avatar(id, model) {
  if (isBot(id)) return h("span", {class:"portrait", "aria-hidden":"true", "data-maker":"bot"}, bot(id));
  const own = AGENTS[id]?.portrait, family = own ? null : familyOf(model), portrait = own ?? (family && "face-" + family.id);
  if (portrait && !loaded.has(portrait)) request(portrait);
  const src = portrait && loaded.get(portrait);
  return h("span", {class:"portrait", "aria-hidden":"true", "data-portrait":portrait, "data-maker":own ? "own" : family?.maker ?? "none"},
    src ? picture(src) : own ? AGENTS[id].name.slice(0, 2) : family ? family.name.slice(0, 2) : silhouette());
}
