// The SSO round trip replaces the fragment. Keep only known destinations in this tab.
import { snifferRoute } from "./sniffer-route.js";

const storageKey = "office.returnCard";
const sections = new Set(["#broker-admin", "#pool", "#models", "#usage", "#summary",
  "#queues", "#broker-requests", "#broker-subscriptions",
  "#family-tree", "#tasks", "#inbox", "#connectors", "#agent-access", "#processing", "#approvals", "#hub",
  "#agents-live", "#people", "#executors",
  "#office", "#team", "#broker", "#finance", "#vera",
  "#projects", "#prompt-proposals", "#sla", "#office-journal",
  "#agent-usage", "#schedule", "#automation", "#access", "#policy", "#log",
  "#broker-models", "#assignment", "#sources", "#vera-progress", "#vera-connect",
  "#vera-search", "#vera-wiki", "#vera-events", "#vera-people", "#vera-dupes", "#vera-approvals",
  "#department", "#disconnected", "#org", "#duties", "#dispatch", "#tools", "#knowledge", "#flows"]);
const canReturn = hash => sections.has(hash) ||
  /^#(?:prompt-proposals|studio-run):[A-Za-z0-9_.-]{1,128}$/.test(hash) ||
  (hash.startsWith("#") && snifferRoute(hash.slice(1)) != null) ||
  /^#(?:(?:event|inbox):[1-9][0-9]{0,18}|task:[a-zA-Z0-9_.-]{1,64}:[^#?\s]{1,512})$/.test(hash);

document.querySelector('a[href="login"]')?.addEventListener("click", () => {
  try {
    sessionStorage.removeItem(storageKey);
    if (canReturn(location.hash)) sessionStorage.setItem(storageKey, location.hash);
  } catch { /* Storage may be disabled. Login still works. */ }
});

export function returnCard() {
  try {
    const hash = sessionStorage.getItem(storageKey);
    sessionStorage.removeItem(storageKey);
    if (hash && canReturn(hash)) return hash;
  } catch { /* Continue to the desktop. */ }
  return "";
}
