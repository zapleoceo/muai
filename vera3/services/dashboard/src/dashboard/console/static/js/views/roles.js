/** Распределение обязанностей команды. Частота дежурств не доказывает выполнение запуска. */
import { departmentView } from "./department.js";
import { box, button, h, icon, span, sub } from "../kit.js";

export const memoryLink = ctx => button("Память Веры", () => ctx.open("vera", "sources"), "plain", "vera");

export async function roles(ctx) {
  const team = await ctx.teamData().catch(() => null);
  const budget = team?.local_agents?.find(a => a.agent_def_id === "office-budget");
  const duties = [
    ["tasks", "Dot", "Принимает поручения и распределяет их между исполнителями.", "Офис"],
    ["exec", "Диспетчер Acer", "Следит за очередью и передаёт поручения сессиям на Acer.", "Диспетчер"],
    ["links", "Новый диспетчер", "Проверяет адресную доставку во входящие агента.", "Эксперимент"],
    ["jobs", "Claude Duet", "Проверяет почту в резервном режиме.", "Каждый час"],
    ["clock", "Claude Duet", "Напоминает исполнителям об открытых поручениях.", "Каждые 2 часа"],
    ["wallet", budget?.name || "Бюджет", budget?.policy?.role || "Сверка финансов",
      !budget ? "Статус неизвестен" : budget.active ? "Локальная проверка" : "Нет разрешённых источников"],
  ];
  const page = box("pad ag-team",
    box("row between wrap", h("h1", {}, "Роли и дежурства"), memoryLink(ctx)),
    sub("Распределение работы и периодичность по регламенту Офиса. Время последней активности видно в команде."),
    box("ag-roles", ...duties.map(([symbol, name, role, cadence]) =>
      h("article", {}, span(icon(symbol, 19), "ag-avatar"),
        box("copy", h("b", {}, name), span(role)), span(cadence, "ag-cadence")))));
  if (!team) page.append(sub("Studio не отвечает. Статус локальных проверок недоступен."));
  if (team?.agents.some(a => a.active)) page.append(await departmentView(ctx, "duties"));
  return page;
}
