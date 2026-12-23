"""Перевод <time data-utc> в часовой пояс браузера."""
from __future__ import annotations

TZ_FOOTER = '<footer id="tz-note" class="tz-note"></footer>'

# Переводит все <time data-utc> в часовой пояс браузера. Запускается сразу
# (скрипт в конце body — DOM уже готов).
TZ_SCRIPT = """<script>
(function(){
  var M=['января','февраля','марта','апреля','мая','июня','июля','августа','сентября','октября','ноября','декабря'];
  function p(n){return String(n).padStart(2,'0');}
  function sameDay(a,b){return a.getFullYear()===b.getFullYear()&&a.getMonth()===b.getMonth()&&a.getDate()===b.getDate();}
  // Одна форма даты на весь дашборд: «25 мая 2026, 14:03»; недавнее — «сегодня, 14:03», «вчера, 14:03».
  function fmt(d,k){
    var h=p(d.getHours()),m=p(d.getMinutes()),s=p(d.getSeconds());
    if(k==='time')return h+':'+m;
    var day=d.getDate()+' '+M[d.getMonth()]+' '+d.getFullYear();
    if(k==='date'||k==='date_human')return day;
    var now=new Date(),yest=new Date(now.getFullYear(),now.getMonth(),now.getDate()-1);
    var label=sameDay(d,now)?'сегодня':sameDay(d,yest)?'вчера':day;
    return label+', '+h+':'+m+(k==='datetime_sec'?':'+s:'');
  }
  function localize(root){
    (root||document).querySelectorAll('time[data-utc]').forEach(function(el){
      var iso=el.getAttribute('data-utc'),d=new Date(iso);
      if(isNaN(d.getTime()))return;
      el.textContent=fmt(d,el.getAttribute('data-fmt')||'datetime');
      el.title='UTC: '+iso;
    });
    var tz=document.getElementById('tz-note');
    if(tz&&!tz.dataset.done){
      // Offset — единственное, что реально определяет показанное время.
      // Название зоны (Asia/Bangkok и т.п.) берётся из настроек ОС/браузера
      // и может отличаться от твоего города при том же offset — города UTC+7
      // (Джакарта, Бангкок, Хошимин) показывают ОДНО И ТО ЖЕ время.
      var off=-new Date().getTimezoneOffset();
      var oh=Math.floor(Math.abs(off)/60),om=Math.abs(off)%60;
      var offStr='UTC'+(off>=0?'+':'-')+oh+(om?':'+p(om):'');
      var zone='';
      try{zone=Intl.DateTimeFormat().resolvedOptions().timeZone;}catch(e){}
      tz.textContent='Время — в вашем часовом поясе, '+offStr+(zone?' ('+zone+')':'');
      tz.dataset.done='1';
    }
  }
  localize();
})();
</script>"""
