export function snifferRoute(key) {
  if (key === "sniffer") return { routeKey: key, page: "overview" };
  const match = /^sniffer:(database|session|(request|user):([1-9][0-9]{0,18}))$/.exec(key);
  if (!match || (match[3] && BigInt(match[3]) > 9223372036854775807n)) return null;
  return { routeKey: key, page: match[2] ?? match[1], id: match[3] };
}
