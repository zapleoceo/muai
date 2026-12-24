const capabilities = {
  chat: "Чат", "chat:fast": "Быстрый чат", "chat:smart": "Умный чат",
  "chat:deep": "Глубокий анализ", embedding: "Векторизация", vision: "Анализ изображений",
  image: "Генерация изображений", video: "Видео", speech: "Озвучка", transcription: "Распознавание речи",
};

/** Display names of chains; the key stays the identity. A name follows the code that calls the chain. */
const chains = {
  "agent.office": "Диспетчер", "agent.office.finance": "Финансист", "agent.office.pm": "PM",
  "agent.office.qa": "ОТК", "agent.office.nightly": "Ночной аналитик", "agent.memory": "Память Веры",
  "agent.sniffer": "Сниффер", "agent.triage": "Разбор входящих",
  "agent.media-vision": "Распознавание изображений", "agent.session-parser": "Разбор сессий",
  "chat-fast": "Быстрый чат", "chat-smart": "Умный чат",
  "video.generate": "Генерация видео", "video.recognize": "Распознавание видео",
};

/** An unknown chain keeps its key: a guessed name would hide what it is. */
export const chainName = key => Object.hasOwn(chains, key) ? chains[key] : key;
export const chainTitle = key => chainName(key) === key ? key : chainName(key) + " · " + key;

export const capabilityName = name => Object.hasOwn(capabilities, name) ? capabilities[name] : name;
