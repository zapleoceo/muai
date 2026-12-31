/** Координаты DOM переводятся в единицы полотна, общий масштаб не меняет маршруты. */
export function sceneBox(node) {
  const box=node.getBoundingClientRect();
  const scale=node.offsetWidth>0 ? box.width/node.offsetWidth : 1;
  return {left:box.left,top:box.top,width:box.width/scale,height:box.height/scale,scale};
}

export function localRect(node,box) {
  const r=node.getBoundingClientRect(), scale=box.scale??1;
  return {left:(r.left-box.left)/scale,top:(r.top-box.top)/scale,
    right:(r.right-box.left)/scale,bottom:(r.bottom-box.top)/scale,
    width:r.width/scale,height:r.height/scale};
}
