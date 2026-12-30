/** Принятые предложения рядом с редактором соответствующей инструкции. */
import { api, button, h, modal } from "../kit.js";
import { when } from "../format.js";
import { effectText } from "./prompt-proposals.js";

export function acceptedHistory(keys) {
  return button("Принятые правки",async()=>{
    const body=modal("Принятые правки",h("p",{},"Загрузка…"));
    try{
      const selected=typeof keys==="function" ? keys() : keys;
      const answers=await Promise.all(selected.map(key=>api("prompt-proposals/accepted?"+new URLSearchParams({key}))));
      const items=answers.flatMap(data=>data.items).filter(item=>selected.includes(item.key) && ["accepted","reverted"].includes(item.status))
        .sort((a,b)=>(b.decided_at||"").localeCompare(a.decided_at||""));
      body.replaceChildren(...items.map(item=>h("article",{class:"tile stack"},
        h("b",{},item.label),h("small",{},when(item.decided_at)),h("p",{},item.reason),
        h("p",{},item.status==="reverted" ? "Прежний текст возвращён" : effectText(item)||"Правка принята"))),
        ...(!items.length ? [h("p",{},"Принятых правок этой инструкции пока нет.")] : []));
    }catch(err){body.replaceChildren(h("p",{role:"alert"},"Не удалось загрузить принятые правки. "+err.message));}
  },"plain","clock");
}
