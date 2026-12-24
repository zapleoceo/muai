"""Основа дизайн-системы: токены, сброс, типографика, оболочка и навигация.

Тёмная тема одна, значения те же, что у тёмной темы пульта (`console/static/css/tokens.css`):
обои, стеклянная карточка, один синий акцент; зелёный, жёлтый и красный остаются статусами.
Движение короткое (120–200 мс) и выключается при `prefers-reduced-motion`. Псевдонимы
`--vera-*` оставлены: на них ссылается страничный CSS и скрипты.
"""
from __future__ import annotations

TOKENS_CSS = """
:root{color-scheme:dark;
--bg:#1e1e22;--bg-raised:#1e1e22;--bg-inset:#1e1e22;--surface:#1c1c1e;--surface-2:#2c2c2e;--surface-3:#3a3a3c;
--line:rgba(255,255,255,.1);--line-strong:rgba(255,255,255,.2);
--text:#f5f5f7;--text-strong:#fff;--muted:#c0c0c6;--faint:#bcbcc2;
--accent:#409cff;--accent-strong:#7accf8;--accent-ink:#0b0b1f;--accent-soft:rgba(10,143,216,.18);--accent-line:rgba(122,204,248,.42);
--accent-fill:#007ac0;--ok:#5ee07a;--warn:#ffb176;--err:#ffa3a5;
--ok-bg:rgba(94,224,122,.13);--warn-bg:rgba(255,177,118,.13);--err-bg:rgba(255,163,165,.13);
--r-sm:8px;--r-md:8px;--r-lg:12px;--r-pill:999px;
--shadow-1:none;--shadow-2:0 12px 32px rgba(0,0,0,.42);
--glass:rgba(28,28,30,.94);--ease:cubic-bezier(.2,.8,.3,1);--fast:.12s;--mid:.16s;
--font:-apple-system,BlinkMacSystemFont,"Inter Variable",system-ui,"Segoe UI",Roboto,sans-serif;
--mono:ui-monospace,"JetBrains Mono","SF Mono",Consolas,monospace;
--vera-ok:var(--ok);--vera-warn:var(--warn);--vera-err:var(--err);--vera-muted:var(--muted);
--vera-surface:var(--surface);--vera-line:var(--line);--vera-ok-bg:var(--ok-bg);
--vera-warn-bg:var(--warn-bg);--vera-err-bg:var(--err-bg);--vera-on-err:#2b0a0c}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation-duration:.01ms!important;
animation-iteration-count:1!important;transition-duration:.01ms!important;scroll-behavior:auto!important}}
"""

BASE_CSS = """
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;scroll-padding-top:5rem}
body{margin:0;min-height:100vh;font:14px/1.43 var(--font);color:var(--text);-webkit-font-smoothing:antialiased;
background:radial-gradient(ellipse 68% 52% at 90% -9%,#004b88,transparent),
radial-gradient(ellipse 65% 73% at -8% 86%,#007dc4,transparent),
radial-gradient(ellipse 41% 64% at 94% 109%,#00adee,transparent),#001a44;background-attachment:fixed}
@view-transition{navigation:auto}
main.container{max-width:68rem;margin:0 auto;padding:0 1.25rem 3rem;animation:rise .38s var(--ease) both}
main.container.wide{max-width:96rem}
main.narrow{max-width:30rem;margin:12vh auto 0}
main.narrow>article{background:rgba(30,30,34,.8);border:0;border-radius:20px;padding:24px;box-shadow:0 30px 80px rgba(0,0,0,.55);
backdrop-filter:blur(20px) saturate(1.8);-webkit-backdrop-filter:blur(20px) saturate(1.8)}
main button:not(.secondary,.outline,.ghost,.danger,.danger-solid,.btn){color:#fff;background:var(--accent-fill);box-shadow:none}
main :is(button,.btn,a[role=button]){border-radius:var(--r-pill);min-height:32px;padding-block:4px;font-weight:500;transform:none}
@media (prefers-reduced-transparency:reduce),(prefers-contrast:more){main.narrow>article{background:var(--bg);
backdrop-filter:none;-webkit-backdrop-filter:none}}
@keyframes rise{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
h1,h2,h3,h4{margin:0 0 .5em;line-height:1.2;color:var(--text-strong);letter-spacing:-.01em;font-weight:600}
h1{font-size:26px}h2{font-size:22px}h3{font-size:15px}
h4{font-size:.72rem;letter-spacing:.09em;text-transform:uppercase;color:var(--muted);font-weight:600;margin:1.6rem 0 .6rem}
p{margin:0 0 .9rem}
a{color:var(--accent-strong);text-decoration:none;transition:color var(--fast)}
a:hover{color:var(--text-strong)}
small,.small{font-size:.85rem}
code,kbd,pre{font-family:var(--mono);font-size:.86em}
code{background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:.08em .4em}
pre{background:var(--bg-inset);border:1px solid var(--line);border-radius:var(--r-md);padding:1rem;overflow:auto}
kbd{background:var(--surface-3);border:1px solid var(--line-strong);border-bottom-width:2px;border-radius:5px;padding:.05em .4em}
hr{border:0;border-top:1px solid var(--line);margin:1.4rem 0}
blockquote{margin:.6rem 0;padding:.1rem 0 .1rem .9rem;border-left:2px solid var(--accent-line);color:var(--muted)}
dl{margin:0}
::selection{background:var(--accent-soft);color:var(--text-strong)}
:focus{outline:none}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:var(--r-sm)}
::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-thumb{background:var(--surface-3);border-radius:8px;border:2px solid var(--bg)}
.muted,.mute{color:var(--muted)}.small{font-size:.85rem}.nowrap{white-space:nowrap}.err,.error{color:var(--err)}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.overflow-auto{overflow-x:auto}
.tz-note{margin-top:3rem;font-size:.72rem;text-align:center;color:var(--faint)}
"""

NAV_CSS = """
nav.top{position:sticky;top:.7rem;z-index:30;display:flex;align-items:center;justify-content:space-between;
gap:.6rem;margin:.7rem 0 1.8rem;padding:.4rem .5rem .4rem .9rem;background:var(--glass);
backdrop-filter:blur(26px) saturate(1.6);-webkit-backdrop-filter:blur(26px) saturate(1.6);
border:1px solid var(--line);border-radius:var(--r-lg);box-shadow:var(--shadow-2)}
nav.top ul{display:flex;align-items:center;gap:.15rem;list-style:none;margin:0;padding:0;flex-wrap:wrap}
nav.top li{margin:0;padding:0}
nav.top .brand{display:flex;align-items:center;gap:.55rem;font-weight:650;letter-spacing:-.01em;color:var(--text-strong);margin-right:.7rem}
nav.top .orb{width:1.05rem;height:1.05rem;border-radius:50%;background:conic-gradient(from 210deg,#409cff,#7accf8,#007dc4,#409cff);
box-shadow:0 0 18px rgba(64,156,255,.55)}
nav.top a{display:block;padding:.38rem .8rem;border-radius:var(--r-pill);color:var(--muted);font-size:.9rem;
transition:background var(--fast),color var(--fast)}
nav.top a:hover{color:var(--text-strong);background:rgba(255,255,255,.05)}
nav.top a[aria-current=page]{color:var(--text-strong);background:var(--accent-soft);box-shadow:0 0 0 1px var(--accent-line) inset}
nav.top .out{font-size:.82rem}
nav.top svg{width:1rem;height:1rem;vertical-align:-.15em}
nav.top .menu{position:relative;margin:0;padding:0;border:0;background:transparent}
nav.top .menu>summary{display:flex;align-items:center;justify-content:center;width:2.2rem;height:2.2rem;padding:0;border-radius:var(--r-pill);
color:var(--muted);cursor:pointer;list-style:none;transition:background var(--fast),color var(--fast)}
nav.top .menu>summary::before{display:none}
nav.top .menu>summary:hover,nav.top .menu[open]>summary,nav.top .menu>summary.on{color:var(--text-strong);background:var(--accent-soft)}
nav.top .menu-pop{position:absolute;right:0;top:calc(100% + .5rem);min-width:11rem;padding:.35rem;display:grid;background:var(--glass);
backdrop-filter:blur(26px);border:1px solid var(--line-strong);border-radius:var(--r-md);box-shadow:var(--shadow-2);animation:pop .18s var(--ease)}
nav.top .menu-pop a{border-radius:var(--r-sm);padding:.6rem .8rem}
nav.top .menu-pop form{margin:0}nav.top .menu-pop button.out{width:100%;justify-content:flex-start;padding:.6rem .8rem;border-radius:var(--r-sm);background:transparent;border-color:transparent;box-shadow:none;color:var(--text);font-weight:inherit}
nav.top .menu-pop button.out:hover{background:rgba(255,255,255,.06);color:var(--text-strong);filter:none;transform:none}
.ico-svg{width:1.15em;height:1.15em;stroke:currentColor;fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;vertical-align:-.2em}
@media (pointer:coarse),(max-width:640px){button,a[role=button],.btn,select,input:not([type=checkbox]):not([type=radio]),
nav.top a,nav.top .menu>summary,a.chip,.chip{min-height:44px}
nav.top .menu>summary{width:44px}.chip,a.chip{align-items:center}}
@media (max-width:640px){nav.top{top:.3rem;border-radius:var(--r-md);padding:.35rem;flex-wrap:nowrap}nav.top ul{flex-wrap:nowrap}
nav.top .brand span.word{display:none}nav.top a{padding:.4rem .42rem;font-size:.82rem}nav.top .brand{margin-right:.2rem}nav.top .menu>summary{width:40px}}
.page-head{display:flex;align-items:flex-end;justify-content:space-between;gap:1rem;flex-wrap:wrap;margin:0 0 1.2rem}
.page-head h1,.page-head h2{margin:0}.page-head p{margin:.2rem 0 0;color:var(--muted)}
.crumb{font-size:.85rem;margin:0 0 .6rem;color:var(--muted)}
.day{margin:1.6rem 0 .4rem;font-size:.72rem;text-transform:uppercase;letter-spacing:.09em;color:var(--muted);font-weight:600}
"""
