/** Поток Пульта: тема будит только видимые блоки, которые на неё подписаны (visible.js). */
import { startLive } from "../live.js";
import { refreshNames } from "../names.js";
import { store } from "../store.js";
import { wakeShown } from "../visible.js";
import { reloadArrangement } from "./arrange.js";

export function deskLive({desk, layout, named, visibleBoard}) {
  const repaint = learned => {
    if (!learned) return;
    desk.repaintNames();
    visibleBoard()?.renamed();
  };

  function change(topics) {
    const all = topics === null;
    if (all || topics.has("tasks")) void refreshNames().then(repaint);
    if (all || topics.has("prefs")) { void layout.remote(); void reloadArrangement(); }
    for (const [topic, cursor] of all ? [["*", null]] : topics) {
      void store.topic(topic, cursor);
      wakeShown(topic);
    }
  }

  void named.then(repaint);
  startLive(change, values => {
    for (const [topic, cursor] of values) store.topic(topic, cursor, {initial: true});
  });
}
