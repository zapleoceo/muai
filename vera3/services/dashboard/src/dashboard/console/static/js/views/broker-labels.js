const capabilities = {
  chat: "Чат", "chat:fast": "Быстрый чат", "chat:smart": "Умный чат",
  "chat:deep": "Глубокий анализ", embedding: "Векторизация", vision: "Анализ изображений",
  image: "Генерация изображений", video: "Видео", speech: "Озвучка", transcription: "Распознавание речи",
};

export const capabilityName = name => Object.hasOwn(capabilities, name) ? capabilities[name] : name;
