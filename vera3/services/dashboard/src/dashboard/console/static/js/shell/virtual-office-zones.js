/** Состав полотна: 11 стадий по порядку, 6 ветвей, их ответственные и место карточки по данным её PR. */

/** Порядок стадий. Разработка — комната со столами, остальные места — участки. */
export const STAGES = ["in","dispatch","pm","queue","offer","dev","check","ci","release","deploy","done"];
export const BRANCHES = ["ask","hold","watch","special","full","out"];

/** Кто отвечает за зону. Это роль, а не отметка присутствия. */
export const OWNERS = {
  in:"Каналы и Пульт", dispatch:"Программа разбора", pm:"PM", queue:"Без держателя", offer:"PM и Диспетчер",
  dev:"Исполнители", check:"Исполнитель", ci:"GitHub", release:"Сервер выпуска", deploy:"Сервер выпуска",
  done:"Держатель карточки", ask:"Дот, Дуэт, владелец", hold:"Держатель и PM", watch:"Контроль сроков",
  special:"Роли по вызову", full:"GitHub", out:"Автор, проверяют Дот или Дуэт",
};

/** Участки без своего работника: табличка, число и номера карточек, мебели нет. */
export const PLAIN = new Set(["offer","ci","release","deploy","done","ask","hold","full"]);

/** Стадию задаёт доска. Свежие данные GitHub только уточняют, на каком шаге выпуска карточка. */
export function releaseStep(item) {
  const stage = item.board_stage;
  const pulls = (item.revisions ?? []).filter(r => r.state !== "closed");
  if (!pulls.length || pulls.some(r => r.sync !== "fresh" || r.ambiguous || r.changed)) return stage;
  if (stage === "check") return pulls.some(r => r.state === "open" && ["running","failed"].includes(r.ci)) ? "ci" : stage;
  return pulls.every(r => r.state === "merged") ? "deploy" : stage;
}

/** Возврат — карточка ушла со сдачи или выпуска назад к работе либо от исполнителя назад в очередь. */
export function isReturn(from, to) {
  const order = place => place?.startsWith("person:") ? STAGES.indexOf("dev") : STAGES.indexOf(place);
  const a = order(from), b = order(to);
  return a > b && b >= 0 && b <= STAGES.indexOf("dev");
}
