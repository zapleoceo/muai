/** Портреты агентов: один каталог для карты Офиса, карты связей и панелей. */
import { h } from "./dom.js";
import { colorOf } from "./ui.js";

/** Постоянный id агента или роли → портрет, имя и роль. Владелец — живой человек, портрета у него нет. */
export const AGENTS = {
  owner:{name:"Владелец", role:"Отвечает на вопросы агентов"},
  dispatcher:{portrait:"mail_sorter", name:"Диспетчер", role:"Разбирает входящие и раздаёт работу"},
  pm:{portrait:"manager_assistant", name:"Координация", role:"Готовит задания и координирует исполнителей"},
  developer:{portrait:"automation", name:"Разработчики", role:"Выполняют задачи разработки"},
  otk:{portrait:"reviewer", name:"ОТК", role:"Проверяет результаты перед приёмкой"},
  finance:{portrait:"accountant", name:"Финансист", role:"Разбирает финансовые операции"},
  vera:{portrait:"support", name:"Вера", role:"Хранит память и источники"},
  watch:{portrait:"loss_analyst", name:"Сторож", role:"Следит за сроками и проблемными карточками"},
  duet:{portrait:"mentor", name:"Duet", role:"Сессии Claude Duet"},
  dot:{portrait:"stik", name:"DOT", role:"Сессии DOT"},
  secretary:{portrait:"desk_secretary", name:"Секретарь", role:"Разбирает входящие и готовит ответы"},
  translator:{portrait:"translator", name:"Переводчик", role:"Переводит тексты"},
  transcriber:{portrait:"call_reviewer", name:"Расшифровщик", role:"Распознаёт речь и изображения"},
  investigator:{portrait:"answer_reviewer", name:"Сыщик-поисковик", role:"Ищет сведения и связи"},
  analyst:{portrait:"analyst", name:"Аналитик Студии", role:"Выполняет аналитические задачи"},
  sniffer:{portrait:"lead_scout", name:"SnifferBot", role:"Ищет объявления"},
};
// Лица сессий и профилей. Не пересекаются с каталогом, поэтому сессия не похожа на свой отдел.
const SESSIONS = ["agent","proofreader","crm_importer","screener","marketer","seller","vacancy_writer","recruiter",
  "methodist","illustrator","market_analyst"];

/** Ключ сессии одинаков на всех экранах и переживает переподключение: имя сессии, иначе её подпись. */
export const sessionKey = s => String(s?.session_name || s?.session || s?.label || s?.agent || "").toLowerCase();

const STORE = "vera.portraits", KEPT = 200;
const own = id => Object.hasOwn(AGENTS, id);
function preferred(id) {
  let n = 37;
  for (const c of id) n = (n * 31 + c.charCodeAt(0)) >>> 0;
  return n % SESSIONS.length;
}
let given = new Map();
try { given = new Map(JSON.parse(localStorage.getItem(STORE)) ?? []); } catch { /* хранилище закрыто: лица живут до перезагрузки */ }

/** Лицо сессии задаёт её ключ; занятое другим участником на связи уступается. Выданное лицо больше не меняется. */
export function claimPortraits(ids) {
  const live = [...new Set(ids)].filter(id => !own(id)).sort(), fresh = live.filter(id => !given.has(id));
  if (!fresh.length) return;
  const taken = new Set(live.map(id => given.get(id)));
  for (const id of fresh) {
    const from = preferred(id), order = [...SESSIONS.slice(from), ...SESSIONS.slice(0, from)];
    const face = order.find(name => !taken.has(name)) ?? order[0];
    taken.add(face);
    given.set(id, face);
  }
  try { localStorage.setItem(STORE, JSON.stringify([...given].slice(-KEPT))); } catch { /* то же */ }
}

export function portraitOf(id) {
  return own(id) ? AGENTS[id].portrait ?? null : given.get(id) ?? SESSIONS[preferred(id)];
}

const words = name => (name || "").split(/[^\p{L}\p{N}]+/u).filter(Boolean);
function initials(name) {
  const [a, b] = words(name);
  return (!a ? "?" : b ? a[0] + b[0] : a.slice(0, 2)).toUpperCase();
}

const loaded = new Map();
const picture = src => h("img", {src, alt:"", draggable:false});

/** Файл запрашивается один раз за жизнь страницы. Пока его нет, остаются инициалы. */
function request(portrait) {
  const src = `/console/library/avatars/${portrait}-128.webp`;
  loaded.set(portrait, null);
  const probe = new Image();
  probe.onload = () => {
    loaded.set(portrait, src);
    for (const node of document.querySelectorAll(`[data-portrait="${portrait}"]`)) node.replaceChildren(picture(src));
  };
  probe.src = src;
}

/** Портрет агента по его постоянному id; имя рядом, поэтому сам портрет от чтения с экрана скрыт. */
export function avatar(id, name = AGENTS[id]?.name) {
  const portrait = portraitOf(id);
  if (portrait && !loaded.has(portrait)) request(portrait);
  const src = portrait && loaded.get(portrait);
  const node = h("span", {class:"portrait", "aria-hidden":"true", "data-portrait":portrait},
    src ? picture(src) : initials(name));
  node.style.setProperty("--portrait-color", colorOf(id));
  return node;
}
