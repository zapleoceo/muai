const kinds = {created:"Новая задача",claimed:"Взята в работу",progress:"Прогресс",blocked:"Блокировка",
  unblocked:"Блокировка снята",question:"Вопрос",answered:"Ответ",done:"Завершение",cancelled:"Отмена",
  lease_expired:"Истекла аренда",ci_failed:"Ошибка CI",usage:"Вызов модели",
  telegram:"Telegram",slack:"Slack",gmail:"Gmail",instagram:"Instagram",trello:"Trello",voice:"Голос"};
export const eventName = kind => Object.hasOwn(kinds, kind) ? kinds[kind] : kind;
