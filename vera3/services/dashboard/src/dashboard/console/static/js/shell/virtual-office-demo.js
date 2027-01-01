/** Показ движения по кнопке: вымышленные номера D-…, без чтений, записей и отправок. */
const STEPS = [["pm","watch"],["hold","ci"],["release","out"],["check","queue",true]];

export function officeDemo({floor, air, news}) {
  const node = id => floor.querySelector(`[data-vo-station="${id}"]`);
  const steps = STEPS.map(([from, to, back], i) => ({from:node(from), to:node(to), back, talk:i===0, demo:true, text:"D-" + (101 + i)}));
  news.textContent = "Демо: обращение, две передачи и возврат. Данные не меняются.";
  air.play(steps.filter(step => step.from && step.to));
}
