/** Действующие дежурства профилей Studio. */
import { departmentView } from "./department.js";
import { box, button, h, sub } from "../kit.js";

export const memoryLink = ctx => button("Память Веры", () => ctx.open("vera", "sources"), "plain", "vera");

export async function roles(ctx) {
  const team = await ctx.teamData().catch(() => null);
  const page = box("pad ag-team",
    box("row between wrap", h("h1", {}, "Роли и дежурства"), memoryLink(ctx)),
    button("К маршруту задач", () => ctx.open("team", "agents-live"), "text", "team"));
  if (!team) page.append(sub("Данные дежурств Studio недоступны"));
  else if (team.agents.some(a => a.active)) page.append(await departmentView(ctx, "duties"));
  else page.append(sub("Нет активных профилей Studio с дежурствами"));
  return page;
}
