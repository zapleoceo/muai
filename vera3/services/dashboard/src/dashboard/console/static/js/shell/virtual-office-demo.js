/** Показ движения по кнопке: вымышленные номера D-…, без чтений, записей и отправок. */
const STEPS = [["pm","finance"],["queue","check"],["ci","deploy"],["check","queue",true]];

export function officeDemo({floor, air, news}) {
  const node = id => floor.querySelector(`[data-vo-station="${id}"]`);
  const steps = STEPS.map(([from, to, back], i) => ({from:node(from), to:node(to), back, demo:true, text:"D-" + (101 + i)}));
  news.textContent = "Демо: четыре вымышленные карточки, одна возвращается. Настоящие задачи не меняются.";
  air.play(steps.filter(step => step.from && step.to));
}
