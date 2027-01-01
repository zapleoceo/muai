/** Memos of the chats bound to a project. An agent gets a memo only with a message from that chat. */
import { api } from "../api.js";
import { h } from "../dom.js";

export function projectChats(project) {
  const node = h("form", {class:"pr-chats", hidden:true, "aria-label":"Памятки чатов"});
  let current, dirty = false, busy = false;

  function show(chats) {
    const mark = chat => (chat.text ? "● " : "") + chat.label;
    const options = chats.map(chat => h("option", {value:chat.key}, mark(chat)));
    // The label wraps the list: without its own name the field would be called by the text of every option.
    const picker = h("select", {"aria-label":"Чат"}, ...options);
    const memo = h("textarea", {rows:5, maxLength:2000, placeholder:"Как разбирать сообщения этого чата"});
    const status = h("span", {class:"muted", role:"status"});
    const save = h("button", {type:"submit", class:"primary"}, "Сохранить памятку");
    function choose(key) {
      current = chats.find(chat => chat.key === key);
      picker.value = current.key;
      memo.value = current.text;
      dirty = false;
      save.disabled = true;
      status.textContent = "";
    }
    picker.onchange = () => {
      if (dirty && !confirm("Отменить несохранённую памятку чата?")) picker.value = current.key;
      else choose(picker.value);
    };
    memo.oninput = () => {
      dirty = memo.value !== current.text;
      save.disabled = busy || !dirty;
      status.textContent = dirty ? "Есть изменения" : "";
    };
    node.onsubmit = async event => {
      event.preventDefault();
      if (busy || !dirty) return;
      busy = picker.disabled = memo.disabled = save.disabled = true;
      status.textContent = "Сохраняю…";
      try {
        const result = await api.saveChatRules(memo.value, current.key);
        memo.value = current.text = result.text;
        options[chats.indexOf(current)].textContent = mark(current);
        dirty = false;
        status.textContent = "Сохранено";
      } catch (err) {
        status.textContent = err.message;
      } finally {
        busy = picker.disabled = memo.disabled = false;
        save.disabled = !dirty;
      }
    };
    node.replaceChildren(
      h("h3", {}, "Памятки чатов"),
      h("p", {class:"muted"}, "Агент получает памятку только с сообщением из этого чата. Точкой отмечены чаты с памяткой."),
      h("label", {class:"pr-field"}, "Чат", picker),
      h("label", {class:"pr-field"}, "Памятка чата", memo),
      h("div", {class:"pr-actions"}, save, status));
    choose((chats.find(chat => chat.text) || chats[0]).key);
    node.hidden = false;
  }

  api.chatRules(project).then(({chats}) => { if (chats.length) show(chats); }, err => {
    node.replaceChildren(h("p", {role:"alert"}, "Памятки чатов не загрузились. " + err.message));
    node.hidden = false;
  });
  return {node, dirty:() => dirty || busy};
}
