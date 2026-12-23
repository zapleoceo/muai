"""Общий скрипт служебных страниц: подтверждение в `<dialog>`. Строка, а не f-string:
фигурные скобки JS не экранируются. Подключается `defer` на каждой странице как `/ui/vera.js`."""
from __future__ import annotations

UI_JS = r"""(function(){
'use strict';
function el(tag, cls, text){
  var n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

var dlg = null;
// Один диалог на страницу: текст идёт через textContent, так что имена людей
// из Telegram/Gmail в вопросе остаются текстом, а не разметкой.
function confirmDialog(opts){
  if (!dlg){
    dlg = el('dialog', 'dlg');
    dlg.setAttribute('aria-labelledby', 'dlg-title');
    document.body.appendChild(dlg);
  }
  dlg.textContent = '';
  var title = el('h3', '', opts.title || 'Подтвердите действие');
  title.id = 'dlg-title';
  var actions = el('div', 'dlg-actions');
  var no = el('button', 'secondary', opts.cancelLabel || 'Отмена');
  var yes = el('button', opts.danger ? 'danger-solid' : '', opts.confirmLabel || 'Подтвердить');
  no.type = yes.type = 'button';
  actions.append(no, yes);
  dlg.append(title, el('p', '', opts.message || ''), actions);
  return new Promise(function(resolve){
    var done = function(v){ dlg.close(); resolve(v); };
    no.onclick = function(){ done(false); };
    yes.onclick = function(){ done(true); };
    dlg.oncancel = function(ev){ ev.preventDefault(); done(false); };
    dlg.onclick = function(ev){ if (ev.target === dlg) done(false); };
    dlg.showModal();
    (opts.danger ? no : yes).focus();
  });
}

document.addEventListener('submit', function(e){
  var f = e.target, msg = f.dataset && f.dataset.confirm;
  if (!msg || e.defaultPrevented || f.dataset.confirmed) return;
  e.preventDefault();
  var danger = !!f.querySelector('.danger-solid, .danger');
  confirmDialog({message: msg, danger: danger,
    confirmLabel: (e.submitter && e.submitter.textContent.trim()) || 'Подтвердить'})
    .then(function(ok){
      if (!ok) return;
      f.dataset.confirmed = '1';
      f.requestSubmit(e.submitter || undefined);
    });
});
})();
"""
