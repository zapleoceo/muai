/** Compare complete lines, keeping matching context aligned without an unbounded matrix. */
import { h } from "../dom.js";

function alignment(a,b) {
  const matches = [];
  let i = 0, j = 0, n = a.length, m = b.length;
  while (i<n && j<m && a[i]===b[j]) matches.push([i++,j++]);
  while (n>i && m>j && a[n-1]===b[m-1]) { n--; m--; }
  const width = m-j+1;
  if ((n-i+1)*width <= 250000) {
    const lengths = new Uint32Array((n-i+1)*width);
    const index = (x,y) => (x-i)*width+y-j;
    for (let x=n-1; x>=i; x--) for (let y=m-1; y>=j; y--) {
      const k = index(x,y);
      lengths[k] = a[x]===b[y] ? 1+lengths[k+width+1] : Math.max(lengths[k+width],lengths[k+1]);
    }
    let x=i, y=j;
    while (x<n && y<m) {
      const k = index(x,y);
      if (a[x]===b[y]) matches.push([x++,y++]);
      else if (lengths[k+width] >= lengths[k+1]) x++;
      else y++;
    }
  }
  while (n<a.length) matches.push([n++,m++]);
  matches.push([n,m]);
  return matches;
}

function wording(text, other) {
  if (!text || !other || text===other) return [text];
  const tokens = value=>value.match(/[\p{L}\p{N}\p{M}_]+|\s+|./gu);
  const a = tokens(text), b = tokens(other);
  let start=0, end=a.length, right=b.length;
  while (start<end && start<right && a[start]===b[start]) start++;
  while (end>start && right>start && a[end-1]===b[right-1]) {end--; right--;}
  return [a.slice(0,start).join(""),h("mark",{},a.slice(start,end).join("")),a.slice(end).join("")];
}

export function promptComparison(before,after) {
  const lines = s => s ? s.split(/\r?\n/) : [];
  const a=lines(before), b=lines(after);
  const rows = [];
  let i=0, j=0, deleted=0, inserted=0;
  function row(x,y,changed) {
    const cell = (text,other,index,side) => text===undefined ? h("span",{class:"pp-gap"}) :
      h("div",{class:"pp-cell","data-side":side},
        h("span",{class:"pp-number","aria-hidden":"true"},String(index+1)),
        h("span",{class:"pp-sign"},changed ? (side==="before" ? "−" : "+") : ""),
        h("span",{},...wording(text,other)));
    const left = a[x], right=b[y];
    rows.push(h("div",{class:changed ? "pp-row pp-changed" : "pp-row"},
      cell(left,right,x,"before"),cell(right,left,y,"after")));
  }
  for (const [x,y] of alignment(a,b)) {
    deleted+=x-i; inserted+=y-j;
    while (i<x || j<y) row(i<x ? i++ : -1,j<y ? j++ : -1,true);
    if (i<a.length) row(i++,j++,false);
  }
  return h("section",{class:"pp-diff","aria-label":"Сравнение текстов"},
    h("div",{class:"pp-diff-head"},
      h("span",{},"Было",h("b",{},"−"+deleted)),h("span",{},"Стало",h("b",{},"+"+inserted))),
    h("div",{class:"pp-lines",tabIndex:0},...rows));
}
