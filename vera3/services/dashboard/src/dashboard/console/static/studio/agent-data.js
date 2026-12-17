/** Только привязанные к исполнителю сведения. Доступ в Офис не доказывает подписку. */
export function utc(value) {
  if (!value) return NaN;
  return Date.parse(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : value + "Z");
}

function versioned(name) {
  if (typeof name !== "string" || !/[a-z]/i.test(name) || !/\d/.test(name)) return null;
  return name.trim();
}

// Клиент без модели остаётся в отдельной группе. Его семейство берётся из окружения или подключения.
export const UNKNOWN_FAMILY = "Модель не сообщена";
function familyOf(model, source) {
  const hint = model || source.model_family || [source.runtime, source.principal || source.agent].join(" ");
  if (/(^|[^a-z])(claude|anthropic)/i.test(hint)) return "Anthropic";
  if (/(^|[^a-z])(gpt|openai|codex|o\d+(?![a-z]))/i.test(hint)) return "OpenAI";
  if (source.model_family) return source.model_family;
  return model?.split(/[\s/:-]/, 1)[0] || UNKNOWN_FAMILY;
}

// Архив только скрывает запись по умолчанию. Регистрации и отметки не удаляются.
export const ARCHIVE_DAYS = 7;
const TEST_LABEL = /smoke|(^|[\s_.-])(e2e|test)([\s_.\d-]|$)/i;
export function archived(name, last, now) {
  return TEST_LABEL.test(name || "") || !(now - utc(last) < ARCHIVE_DAYS * 864e5);
}

export function details(source) {
  const model = versioned(source.configured_model);
  const proof = source.response_evidence;
  const served = source.run_id && proof?.source === "response" && proof.run_id === source.run_id
    ? versioned(source.model_served) : null;
  return { model, served, family: familyOf(model || served, source) };
}

// Периоды обновляются независимо. Один самоотчёт ok/low/exhausted не содержит процентов.
function current(samples, now) {
  return samples.filter(s => s?.verified === true && Number.isFinite(s.remaining_percent) &&
    s.remaining_percent >= 0 && s.remaining_percent <= 100 &&
    utc(s.measured_at) <= now && utc(s.resets_at) > now)
    .sort((a, b) => utc(b.measured_at) - utc(a.measured_at))[0];
}

export function groupAccounts(rows, now) {
  const families = new Map();
  for (const row of rows) {
    const source = row.reg || row.session;
    const { family } = details(source);
    if (!families.has(family)) families.set(family, new Map());
    const groups = families.get(family);
    const sub = source.subscription;
    // Непривязанные показываются рядом, общего баланса у них нет.
    const key = sub?.verified === true && sub.label && sub.reference ? sub.reference : null;
    if (!groups.has(key)) groups.set(key, { name: key ? sub.label : null, members: [] });
    groups.get(key).members.push(row);
  }
  let low = 0, measured = 0;
  for (const groups of families.values()) {
    for (const group of groups.values()) {
      if (!group.name) continue;
      const limits = group.members.map(row => (row.reg || row.session).subscription.limits);
      group.window = current(limits.map(l => l?.window), now);
      group.week = current(limits.map(l => l?.week), now);
      group.low = [group.window, group.week].some(s => s && s.remaining_percent < 15);
      if (group.low) low++;
      if (group.window || group.week) measured++;
    }
  }
  return { families, low, measured };
}
