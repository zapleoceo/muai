/** Знаки участков и шкала заполнения. Пять делений, точное число остаётся рядом. */
import { svg } from "../kit.js";

const symbols={
  in:"M3 14L6 5H18L21 14V20H3ZM3 14H8L10 17H14L16 14H21M12 2V11M9 8L12 11L15 8",
  dispatch:"M3 12H9L15 6H21M15 6L9 12L15 18H21M18 3L21 6L18 9M18 15L21 18L18 21",
  pm:"M9 3H15V9H9ZM3 15H9V21H3ZM15 15H21V21H15ZM12 9V12H6V15M12 12H18V15",
  ask:"M4 4H20V16H12L6 21V16H4ZM10 9C10 5 17 7 13 10L12 11M12 13.5V14",
  watch:"M2 12H6L9 5L13 19L16 12H22",
  queue:"M3 6L12 2L21 6L12 10ZM3 11L12 15L21 11M3 16L12 20L21 16",
  offer:"M3 6H12V18H3ZM15 12H22M18 8L22 12L18 16",
  check:"M6 3H18V21H6ZM9 3V6H15V3M9 13L11 15L15 10",
  ci:"M7 7L2 12L7 17M17 7L22 12L17 17M14 4L10 20",
  release:"M5 4V14Q5 18 10 18H19M5 8L9 12M15 14L19 18L15 22M16 3V10L12 14",
  deploy:"M4 15V20H20V15M12 16V3M6 9L12 3L18 9",
  done:"M21 12A9 9 0 1 1 17 4M8 11L12 15L21 5",
  hold:"M21 12A9 9 0 1 1 3 12A9 9 0 1 1 21 12M12 6V12L16 14",
  full:"M3 4H21V11H3ZM3 14H21V21H3ZM6 7.5H8M6 17.5H8",
  out:"M3 4L22 12L3 20L6 12ZM6 12H21",
  dev:"M5 5H19V19H5ZM9 9H15V15H9ZM9 2V5M15 2V5M9 19V22M15 19V22M2 9H5M2 15H5M19 9H22M19 15H22",
  special:"M4 4H10V10H4ZM14 4H20V10H14ZM4 14H10V20H4ZM17 14V20M14 17H20",
};
export function symbol(id) {
  if(!symbols[id])return null;
  return svg("svg",{class:"vo-symbol",viewBox:"0 0 24 24",width:25,height:25,"aria-hidden":"true"},
    svg("path",{d:symbols[id]}));
}
export function gauge(count) {
  if(!Number.isFinite(count)||count<1)return null;
  return svg("svg",{class:"vo-gauge",width:28,height:14,"aria-hidden":"true"},
    ...Array.from({length:5},(_,i)=>svg("rect",{x:6*i,y:10-2.5*i,width:4,height:4+i*2.5,rx:1,opacity:count>i?1:.22})));
}
