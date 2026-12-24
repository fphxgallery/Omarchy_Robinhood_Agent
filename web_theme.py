#!/usr/bin/env python3
"""The report's look: one stylesheet, one script, one page shell, shared by every page.

Dark by default after the 2026-10-08 redesign, with a toggle; the choice is remembered in
the browser and falls back to the device's setting. Monospace throughout, from fonts
already on the device -- the page loads nothing from the internet, so it renders on the
home network with the internet down. The script is inline for the same reason, and does
only presentation: the theme toggle, the chart's range buttons and hover, and sorting the
Book within each sector. Nothing it does reaches the agent.
"""

import datetime
import html
import re

# The Robinhood feather, as a mask: the circle opaque, the feather cut out. Built 2026-10-08
# from Robinhood's "Robinhood Chain Icon.png" (their Webflow CDN, 360px, downloaded with the
# owner's OK), scaled to 96px and keyed on its green channel. Embedded so the page still
# loads nothing from outside; coloured by the theme's up-green through CSS.
LOGO_MASK = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAGAAAABgCAQAAABIkb+zAAAFoklEQVR42u1cUWgURxj+DVKMtHKVClVKoYU++HaigiEGU2xJS5XksJC+SB+2SNFQIYZYJFyKhkSK2NKWhlYi9KVSSwl9qJKEuxCDFkUESw1a6oMlhqR44EkiGpQ4erdzu7czs7P//LN7hc7/dLP/P/N9c7Mz//wzswDUKQVpaIM+mIQiLJXlLpyDfsiwJymo0VQHjdADo1DgoGVSYFpZaGAWNZJWgQO5UNgiyTPLhP+RVgZiyVDyrMMlkFayDlM0Bl95R3pYiTGCHyCD7pVjUB8H/C4r4EvymJVuNTXBLYvwS3ILmm3BH7IO3pUT9ODTMBMb/Kcyy2okTPtiBe/Kvv9e17HSlXKJwS9Nc0ZpGVxLFP5TucZQoB20KWuwHrHh8jL7d3+DMzABV5VO4BTW8bPR+gusX++AdYLanmezzKD0X0CkvAX4B0NrXQNzQstcVPgnycEXYb3mjCO2PxkFfoeFV1Hf2xyVlNGhP+tSwx+J9O+3ScvZoFfAHWL4P0Re48lK+jeJ3v81YgCZlZYW+iY0E8M/jBrAJxUlNqlNb5PCP4ScQk8pypyOb7V1EO3CfKsst1tmtoIUfqeBD/ZlSNmStfNxUgJdsJ+RkMt7CgLfhZR9VGRUX0Pe/k+htoJpMRs7gUUpgQuhtr1Bo3kyYJMSOQ/jcMOniZ9K5/Wn76itulb5eg5qEFijVVOr32iCiMBmJfwjVdri1KlV04Q/pk8D/0Ml/P0BffFg/kizNk9k2yGB/4US/i6u9wu0KwiMadfnVIzGCeCPKuFv4XqX2K83pQQOYyIWdSQRTVV6hev982yB3iIh8E7EWpeXzBoJCKjGnuXcPV5kIwxICbwcudatJcNeY/jblO1/kettLOeICfwdud5s1NdGLB9rBiY/4HkiAj8iah4rmRaM4A8q4e/len2e3CABXBihYD4HnFfC38z1zvjyqwlsQtefMotBzCmDfvWwIFlF+QmshPtoBGmAjAGB1zRXtq8rCVw0QNAG0G9pA+IzrtceeOYl8JVRF+5TRwBU8kAJv4HrfS94WiHwvrHrDneRpqeVgXl3E/wv4fOWcojdPIhTBCsxh2Gu9aqCAI2gDR0p/Haus0eiUdMEXuAaZ6UUa5rACHfcVkgJvE1JoEhKoN07QkvTDsJzLuhh1BEuBx/zVZcqnSUjcA7YVEBHwA1IPYTnYmn/JTYNowMqjuAsi/sso2z/IiGBDN6Zc6Sh+RGjwG002YB3p6sJHOJPXlLAX08cnkzhFzR+Ai/y/APK9v+DFH7BZEnpJ3C6nHtTc31GI2MmcWkvgY08twG1+4iVcox6K8r4Iw+0K1qj/zA5gUY3boMx3sWB7eR5qxXwW8jhL1UWtJiDHRVPZ0a+6eBJBXL44ybB3Upn2VPOuRf72RfHJLz+Frd1Iw+7JdDXQScjZ2OLKoXf4Fjgdp8ohs9NMIAIFyI6UOkcehTjbwLtv93nk7bCKf7ElrSZbPKlq9r/dx5G38sc3Dh2OOeDf7h+jHom0P47mY/zOetG8W3RZkWH6nWNj0j3vOIT4WGDo5rGb5DvLEeV47JgrI6xO97sTrD9peGCbg3jT8u604nB71bNmOGwSrG2dxODfzvsjoba/HpZ73JiBLaZHfrLWjqYqStax1/nQkegnxOCf8f04Ot01fo3btG+ltKhHH97E4KvffRY/iZsSXACi3T4W3z1ZJH0aJSR84y7APHrs9xLCcBHXYAIXkG5B8PoWLaJTOHvHi+DPxP0eNzWN7w6nU8Ufg4I0onE4A/9fxXRMzvPxgp+Rve6SW12pSGwlJpjuRDdBFZTF9+JtCGWr6S7a+djVsAPxPllg3roQZ9zEZ05ifWzDN4z73mCqaoVEk0pcJA0csxyFdRIqoMGtl7W/ThMDzTWzsdhglt5achAv+/zPEX2q491OAuf53kCFEj2kopS4KgAAAAASUVORK5CYII="

def _icon(paths: str) -> str:
    return ('<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" '
            'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '%s</svg>' % paths)


# Line icons drawn here, so the page still loads nothing from outside (2026-10-10).
NAV = (("dashboard", "index.html", _icon(
            '<rect x="3" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="3" '
            'width="7.5" height="7.5" rx="1.5"/><rect x="3" y="13.5" width="7.5" height="7.5" '
            'rx="1.5"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.5"/>'), "Dashboard"),
       ("analyst", "analyst/latest.html", _icon(
            '<path d="M11 3l1.8 4.9L17.7 9.7l-4.9 1.8L11 16.4l-1.8-4.9L4.3 9.7l4.9-1.8z"/>'
            '<path d="M18.5 14.5l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/>'), "Analyst"),
       ("rank", "rank.html", _icon('<path d="M4 6h16"/><path d="M4 12h11"/><path d="M4 18h6"/>'),
        "Top 100"),
       ("trades", "trades.html", _icon(
            '<path d="M7 4L3 8l4 4"/><path d="M3 8h14"/><path d="M17 12l4 4-4 4"/>'
            '<path d="M21 16H7"/>'), "Trades"),
       ("runs", "runs.html", _icon('<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>'),
        "Runs"),
       # Served by web_serve, not written to disk (2026-12-04).
       ("lab", "lab.html", _icon('<path d="M9 3h6"/><path d="M10 3v6.5L4.8 18.2A1.8 1.8 0 0 0 '
                                 '6.3 21h11.4a1.8 1.8 0 0 0 1.5-2.8L14 9.5V3"/>'
                                 '<path d="M7.5 15h9"/>'), "Lab"))
THEME_ICON = _icon('<circle cx="12" cy="12" r="8.5"/>'
                   '<path d="M12 3.5v17a8.5 8.5 0 0 0 0-17z" fill="currentColor"/>')

CSS = r"""
:root{--bg:#0e0e0f;--card:#161618;--card2:#1e1e21;--line:#2a2a2e;--ink:#ececec;--mid:#b4b4ba;
--dim:#85858b;--up:#3ecf8e;--down:#f0605d;--warn:#f2a93b;--accent:#7d97ff;--accent-bg:#252a44;
--up-bg:#12342a;--down-bg:#3a1c1c;--warn-bg:#3a2c12;--soft:#2a2a2e;--purple-bg:#2b2546;--purple:#b7a8ff;
--s1:#5b7cfa;--s2:#9b6bf2;--s3:#e05aa0;--s4:#f2a93b;--s5:#3ecf8e;--s6:#4fb3d9;--s7:#c9a36b;
--s8:#e57d5a;--s9:#8bc34a;--s10:#b0b0b8;--s11:#d9d24f;--cash:#3a3a3f;--pending:#5c5c63;
--bar-lo:#1c3a2e;--bar-mid:#2eaa6e;--bar-hi:#6effaf;--dot:#ffffff;--agent:#d4d4d8;}
:root[data-theme="light"]{--bg:#f4f3ef;--card:#ffffff;--card2:#f1efe8;--line:#e3e1da;--ink:#1b1b19;
--mid:#52514e;--dim:#7d7c77;--up:#13985f;--down:#d13f3c;--warn:#a96a00;--accent:#3355d6;
--accent-bg:#e6ebff;--up-bg:#e1f5ee;--down-bg:#fcebeb;--warn-bg:#faeeda;--soft:#ebe9e2;
--purple-bg:#eeedfe;--purple:#3c3489;--cash:#d6d4cc;--pending:#a9a8a2;
--bar-lo:#d6eee1;--bar-mid:#46b981;--bar-hi:#00c46a;--dot:#1b1b19;--agent:#3d3d3a;}
@media (prefers-color-scheme:light){:root:not([data-theme="dark"]){--bg:#f4f3ef;--card:#ffffff;
--card2:#f1efe8;--line:#e3e1da;--ink:#1b1b19;--mid:#52514e;--dim:#7d7c77;--up:#13985f;--down:#d13f3c;
--warn:#a96a00;--accent:#3355d6;--accent-bg:#e6ebff;--up-bg:#e1f5ee;--down-bg:#fcebeb;
--warn-bg:#faeeda;--soft:#ebe9e2;--purple-bg:#eeedfe;--purple:#3c3489;--cash:#d6d4cc;--pending:#a9a8a2;
--bar-lo:#d6eee1;--bar-mid:#46b981;--bar-hi:#00c46a;--dot:#1b1b19;--agent:#3d3d3a;}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:13px/1.5 ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace}
#silk{position:fixed;inset:0;width:100%;height:100%;z-index:-1;pointer-events:none}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.shell{display:grid;grid-template-columns:84px minmax(0,1fr);min-height:100vh}
.side{display:flex;flex-direction:column;align-items:center;gap:6px;padding:16px 0;border-right:1px solid var(--line);
position:sticky;top:0;height:100vh}
.side .logo{display:block;width:30px;height:30px;margin-bottom:14px;background:var(--up);
-webkit-mask:var(--logo) center/112% no-repeat;mask:var(--logo) center/112% no-repeat;border-radius:50%}
.side .navs{display:flex;flex-direction:column;align-items:center;gap:min(96px,8vh)}
.side a{display:flex;flex-direction:column;width:68px;padding:8px 0;align-items:center;justify-content:center;
gap:4px;border-radius:12px;color:var(--dim);text-decoration:none}
.side a .lb{font-size:10px;letter-spacing:.02em}
.side a:hover{background:var(--card2);color:var(--ink)}.side a.on{background:var(--card2);color:var(--ink)}
.side .grow{flex:1}
.side button{display:flex;align-items:center;justify-content:center;background:none;border:0;color:var(--dim);
cursor:pointer;width:44px;height:44px;border-radius:12px}
.side button:hover{background:var(--card2);color:var(--ink)}
main{max-width:1240px;width:100%;margin:0 auto;padding:16px 20px 40px}
.top{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px}
.crumb{color:var(--dim)}.crumb b{color:var(--ink);font-weight:600}
.crumb a{color:var(--mid)}.crumb a:hover{color:var(--accent);text-decoration:none}.crumb a.home{color:var(--dim)}
.status{display:flex;gap:10px;align-items:center;color:var(--dim);font-size:12px;flex-wrap:wrap}
.pill{font-size:11px;padding:2px 7px;border-radius:6px;white-space:nowrap}
.pill.live{background:var(--up-bg);color:var(--up)}.pill.dry{background:var(--warn-bg);color:var(--warn)}
.pill.up{background:var(--up-bg);color:var(--up)}.pill.down{background:var(--down-bg);color:var(--down)}
.pill.open{background:var(--warn-bg);color:var(--warn)}.pill.adopted{background:var(--up-bg);color:var(--up)}
.pill.tested{background:var(--accent-bg);color:var(--accent)}
.pill.declined{background:var(--soft);color:var(--mid)}.pill.weekly{background:var(--purple-bg);color:var(--purple)}
.tape{overflow:hidden;margin-bottom:12px;
-webkit-mask-image:linear-gradient(90deg,transparent,#000 24px,#000 calc(100% - 24px),transparent);
mask-image:linear-gradient(90deg,transparent,#000 24px,#000 calc(100% - 24px),transparent)}
.tape-track{display:flex;gap:8px;width:max-content;animation:tape var(--tape-s,40s) linear infinite}
.tape-track>div{display:flex;gap:8px}
.tape:hover .tape-track{animation-play-state:paused}
@keyframes tape{from{transform:translateX(0)}to{transform:translateX(calc(-50% - 4px))}}
@media (prefers-reduced-motion:reduce){.tape{overflow-x:auto;-webkit-mask-image:none;mask-image:none}
.tape-track{animation:none}.tape-track>div[aria-hidden]{display:none}}
.chip{display:inline-flex;gap:7px;align-items:center;background:var(--card);border:1px solid var(--line);
border-radius:9px;padding:5px 10px;white-space:nowrap;font-size:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px}
.card h3{font-size:13px;font-weight:600;margin:0 0 8px;display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.card h3 span{font-weight:400;color:var(--dim);font-size:12px}
.grid-top{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.8fr);gap:12px;margin-bottom:12px}
.grid-main{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(0,1fr);gap:12px;align-items:start}
.stack{display:flex;flex-direction:column;gap:12px;min-width:0}
.acct .top{display:flex;justify-content:space-between;align-items:baseline}.acct .chg .small{margin-top:3px}
table.movers{width:100%;border-collapse:collapse;font-size:12px}table.movers td{padding:4px 0;border-top:1px solid var(--line)}
table.movers tr:first-child td{border-top:0}table.movers .mb{width:34%;padding:0 12px}
.mb div{position:relative;height:6px;border-radius:3px;background:var(--soft)}
.mb i{position:absolute;top:0;height:6px;border-radius:3px}.mb .z{left:50%;top:-2px;width:1px;height:10px;background:var(--dim)}
.tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.big{font-size:30px;font-weight:700;letter-spacing:-1px;margin:4px 0 6px}
/* account card (2026-11-12): bigger value and lines, no 'Where the money is' label */
.acct .big{font-size:38px}.acct .hl{font-size:15px;white-space:nowrap;margin-top:2px}.acct .hl .pill{font-size:13px}.acct .alloc{margin-top:18px}
.muted{color:var(--dim)}.small{font-size:12px}.pos{color:var(--up)}.neg{color:var(--down)}.warn{color:var(--warn)}
.alloc{display:flex;gap:3px;margin:8px 0 10px}.alloc span{height:10px;border-radius:3px;min-width:3px}
.legend{width:100%;border-collapse:collapse;font-size:12px}.legend td{padding:3px 0}
.legend .sw{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px}
.range button,.vsbtn button,.period button{background:none;border:0;color:var(--dim);font:inherit;font-size:12px;padding:2px 7px;border-radius:6px;cursor:pointer}
.range button.on,.vsbtn button.on,.period button.on{background:var(--accent-bg);color:var(--accent)}
/* Performance card (2026-11-12): legend in the header, switch for the shaded benchmark */
.card h3 .ptitle{display:flex;align-items:baseline;gap:6px 22px;flex-wrap:wrap;color:var(--ink);font-size:13px;font-weight:600}
.card h3 .plg{display:flex;gap:4px 18px;flex-wrap:wrap}.card h3 .plg>span{color:var(--mid)}
.card h3 .plg i{display:inline-block;width:16px;height:2px;border-radius:2px;vertical-align:middle;margin-right:6px}
.card h3 .ctl{display:flex;gap:10px;flex-shrink:0;white-space:nowrap}
.chart{position:relative}.chart svg{width:100%;height:auto;display:block}
.chart-card{display:flex;flex-direction:column}.chart-card .chart{flex:1;min-height:230px}.chart-card #chart{position:absolute;inset:0}.chart-card #chart svg{height:100%}
.tip{position:absolute;pointer-events:none;background:var(--bg);border:1px solid var(--line);border-radius:8px;
padding:7px 9px;font-size:11px;line-height:1.5;display:none;white-space:nowrap;z-index:2}
table.book{width:100%;border-collapse:collapse;table-layout:fixed}
table.book th{font-size:11px;font-weight:400;color:var(--dim);text-align:right;padding:4px;cursor:pointer;user-select:none}
table.book th:first-child,table.book th.l{text-align:left}table.book th.c{text-align:center;padding-right:10px}table.book th:hover{color:var(--ink)}
table.book td{padding:6px 4px;border-top:1px solid var(--line);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* a holding is two lines: figures, then its bar across the row (2026-11-11) */
table.book .tk{display:inline-block;min-width:4ch}
table.book tr.hbar td{border-top:0;padding:7px 4px 12px}table.book tr.hbar .track{margin:0 4px}
table.book tr.sec td{border-top:0;padding:14px 4px 3px;font-size:11px;color:var(--dim)}
table.book tr.pending td{padding:8px 4px}
table.book tr.foot td{border-top:0;padding-top:12px;font-size:11px;color:var(--dim);white-space:normal}
table.book td[title]{cursor:help}
.num{text-align:right;font-variant-numeric:tabular-nums}
.track{position:relative;height:6px;border-radius:3px;margin-right:6px;background:linear-gradient(90deg,var(--bar-lo) 0%,var(--bar-mid) 90%,var(--bar-hi) 100%)}
.tick{position:absolute;top:-3px;bottom:-3px;width:2px;background:var(--dim)}
.dot{position:absolute;top:-2px;width:10px;height:10px;border-radius:50%;background:var(--dot);box-shadow:0 0 0 2px var(--card)}.cost{position:absolute;top:-7px;width:0;height:0;margin-left:-4px;border-left:4px solid transparent;border-right:4px solid transparent;border-top:5px solid var(--dim)}
.c-stock{width:16%}.c-bar{width:auto}.c-price{width:10%}.c-pl{width:11%}.c-exit{width:8%}
.lead{font-size:14px;line-height:1.45;margin:2px 0 8px}
ul.watch{margin:0;padding-left:16px;font-size:12px;color:var(--mid)}ul.watch li{margin-bottom:4px}
.pill.accent{background:var(--accent-bg);color:var(--accent)}.pill.dim{background:var(--soft);color:var(--mid)}
.pill.warn{background:var(--warn-bg);color:var(--warn)}
.badges{display:inline-flex;gap:3px;margin-left:8px;vertical-align:2px}.badges .pill{font-size:9.5px;padding:1px 5px;letter-spacing:0}
ul.watch li.urgent{color:var(--down)}
.strip{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));padding:12px 4px;margin:12px 0}.strip .cell{padding:2px 16px;border-left:1px solid var(--line);text-align:center;color:inherit;text-decoration:none;min-width:0}.strip .cell:first-child{border-left:0}.strip a.cell:hover .sv{color:var(--accent)}.strip .sv{font-size:18px;font-weight:600;margin:3px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.key{display:flex;flex-wrap:wrap;gap:6px 18px;align-items:center;margin-top:14px;font-size:12px;color:var(--dim)}.key>span{display:inline-flex;align-items:center;gap:7px}.key .kbar{display:inline-block;width:56px;margin:0}.kdot{width:10px;height:10px;border-radius:50%;background:var(--dot);box-shadow:0 0 0 2px var(--card),0 0 0 3px var(--line)}.ktick{width:2px;height:12px;background:var(--dim)}.kcost{width:0;height:0;border-left:4px solid transparent;border-right:4px solid transparent;border-top:5px solid var(--dim)}
a.tk{color:inherit}a.tk:hover{color:var(--accent);text-decoration:none}
.fchip{font:inherit;font-size:12px;background:var(--card);color:var(--mid);border:1px solid var(--line);
border-radius:8px;padding:4px 10px;cursor:pointer}
.fchip.on{background:var(--accent-bg);color:var(--accent);border-color:var(--accent)}
.mv{font-size:11px;margin-right:5px}
li.urgent{color:var(--down);font-weight:600}
.call{padding:9px 13px;border:1px solid var(--down);background:var(--down-bg);border-radius:10px;margin-bottom:12px}
.tr{display:flex;justify-content:space-between;gap:8px;font-size:12px;padding:4px 0;border-top:1px solid var(--line)}
.tr:first-child{border-top:0}
table.list{width:100%;border-collapse:collapse;font-size:12px}
table.list th{font-weight:400;color:var(--dim);text-align:left;padding:5px 4px;font-size:11px}
table.list th.num{text-align:right}
table.list td{padding:6px 4px;border-top:1px solid var(--line);vertical-align:top}
.row{padding:8px 0;border-top:1px solid var(--line)}.row:first-of-type{border-top:0}
.k{font-size:11px;padding:1px 7px;border-radius:6px;background:var(--card2);color:var(--mid);margin-right:6px}
footer{margin-top:16px;font-size:11px;color:var(--dim);text-align:center}
@media (max-width:980px){.grid-top,.grid-main{grid-template-columns:minmax(0,1fr)}
/* one column: Coming up and the analyst go above the Book, the movers below it */
.grid-main .stack{display:contents}.grid-main .stack>.card{order:-1}.grid-main .stack>.card.mvc{order:1}}
.show-sm{display:none}.nw{white-space:nowrap}
@media (max-width:640px){
.strip{grid-template-columns:repeat(2,minmax(0,1fr))}.strip .cell:nth-child(odd){border-left:0}
.strip .cell{padding:4px 10px}
.hide-sm{display:none}.show-sm{display:block;margin-top:3px}.show-sm .pill{white-space:normal;display:inline-block}
table.rk td,table.rk th{padding-left:4px;padding-right:4px}}
@media (max-width:640px){.shell{grid-template-columns:minmax(0,1fr)}
.side{position:fixed;bottom:0;top:auto;left:0;right:0;height:62px;flex-direction:row;justify-content:space-around;
border-right:0;border-top:1px solid var(--line);background:var(--bg);padding:0;z-index:5}
.side .logo,.side .grow{display:none}main{padding:12px 12px 80px}
.side .navs{flex-direction:row;flex:1;min-width:0;gap:0;justify-content:space-around}
.side a{width:auto;padding:6px 2px}.side a .lb{white-space:nowrap;letter-spacing:0;font-size:9.5px}.side button{flex-shrink:0;width:36px}
.c-stock{width:20%}.c-price{width:21%}.c-pl{width:23%}.c-exit{width:14%}table.book{font-size:11px}
table.book .pill{padding:1px 3px;font-size:10px}
.big{font-size:26px}.acct .big{font-size:33px}.acct .hl{font-size:14px;white-space:normal}}
"""

# The page background (2026-12-23): thin drifting lines, dim at the left and brighter at the
# right with a slight colour fringe, drawn by a small WebGL2 shader behind the cards. The
# cards are opaque, so it shows only in the margins and gaps. The phase comes from the clock
# and loops every 600 s, so the 5-minute refresh does not make it jump. Capped near 30 frames
# a second, paused in a hidden tab, one still frame under reduced motion, and simply absent
# without WebGL2. Decoration only: no page depends on it.
SILK_STRENGTH = 0.28
SILK = r"""<canvas id="silk" aria-hidden="true"></canvas>
<script>(function(){
var c=document.getElementById('silk'),root=document.documentElement,
g=c.getContext('webgl2',{alpha:true,premultipliedAlpha:true,antialias:false,powerPreference:'low-power'});
if(!g)return;
var V='#version 300 es\nin vec2 p;void main(){gl_Position=vec4(p,0.,1.);}';
var F=`#version 300 es
precision highp float;uniform vec2 r;uniform float t,s,k,lt;out vec4 o;
float ln(float f,float w,float a){float d=abs(fract(f)-.5);return smoothstep(w+a,max(w-a,0.),d);}
void main(){
 vec2 q=vec2(gl_FragCoord.x,r.y-gl_FragCoord.y)/s,z=r/s,u=q/760.;
 float T=t*6.2831853/600.;
 float f=u.y-.62*u.x+.20*sin(u.x*2.3+T*13.)+.085*sin(u.x*3.7-u.y*2.1-T*19.)+.05*sin(u.y*4.1+u.x+T*9.);
 f*=52.;float a=fwidth(f)*.9;
 vec2 m=(q-z*vec2(.80+.06*sin(T*8.),.58+.10*cos(T*11.)))/(z.y*vec2(.78,.52));
 float e=exp(-dot(m,m)),w=mix(.07,.20,e);
 vec3 l=vec3(ln(f+.07*e,w,a),ln(f,w,a),ln(f-.07*e,w,a));
 float b=mix(.16,1.,e)*k,v=(l.r+l.g+l.b)/3.;
 if(lt>.5){float A=v*b*.55;o=vec4(clamp(vec3(.20)+(v-l)*.9,0.,1.)*A,A);}
 else{vec3 h=l*mix(vec3(.61,.64,.69),vec3(1.),e)*b;o=vec4(h,max(h.r,max(h.g,h.b)));}
}`;
function sh(y,x){var q=g.createShader(y);g.shaderSource(q,x);g.compileShader(q);return q}
var P=g.createProgram();g.attachShader(P,sh(g.VERTEX_SHADER,V));g.attachShader(P,sh(g.FRAGMENT_SHADER,F));
g.linkProgram(P);if(!g.getProgramParameter(P,g.LINK_STATUS))return;
g.useProgram(P);g.bindBuffer(g.ARRAY_BUFFER,g.createBuffer());
g.bufferData(g.ARRAY_BUFFER,new Float32Array([-1,-1,3,-1,-1,3]),g.STATIC_DRAW);
var L=g.getAttribLocation(P,'p');g.enableVertexAttribArray(L);g.vertexAttribPointer(L,2,g.FLOAT,false,0,0);
var U={};['r','t','s','k','lt'].forEach(function(n){U[n]=g.getUniformLocation(P,n)});
var still=matchMedia('(prefers-reduced-motion:reduce)'),light=matchMedia('(prefers-color-scheme:light)'),last=0,id=0;
function draw(){var s=Math.min(devicePixelRatio||1,1.5),w=Math.round(innerWidth*s),h=Math.round(innerHeight*s),
th=root.getAttribute('data-theme')||(light.matches?'light':'dark');
if(c.width!==w||c.height!==h){c.width=w;c.height=h}g.viewport(0,0,w,h);
g.uniform2f(U.r,w,h);g.uniform1f(U.s,s);g.uniform1f(U.k,SILK_K);
g.uniform1f(U.t,still.matches?90:(Date.now()/1000)%600);
g.uniform1f(U.lt,th==='light'?1:0);g.drawArrays(g.TRIANGLES,0,3)}
function loop(n){id=0;if(n-last>32){last=n;draw()}go()}
function go(){if(!id&&!document.hidden&&!still.matches)id=requestAnimationFrame(loop)}
function re(){draw();go()}
addEventListener('resize',re);document.addEventListener('visibilitychange',go);
still.addEventListener('change',re);light.addEventListener('change',re);
new MutationObserver(re).observe(root,{attributes:true,attributeFilter:['data-theme']});re();
})();</script>""".replace("SILK_K", "%g" % SILK_STRENGTH)

JS = r"""
(function(){
  var KEY='rh-theme', root=document.documentElement;
  function stored(){try{return localStorage.getItem(KEY)}catch(e){return null}}
  function apply(t){if(t)root.setAttribute('data-theme',t);else root.removeAttribute('data-theme')}
  apply(stored());
  window.rhToggleTheme=function(){
    var cur=root.getAttribute('data-theme')||
      (window.matchMedia&&matchMedia('(prefers-color-scheme: light)').matches?'light':'dark');
    var next=cur==='dark'?'light':'dark'; apply(next);
    try{localStorage.setItem(KEY,next)}catch(e){}
    if(window.rhDraw)window.rhDraw();
  };
  // The morning sign-in check writes /auth.json; a failure turns the mode pill red on
  // every page within one refresh, without waiting for the evening run.
  function authPill(){
    var p=document.getElementById('modepill');if(!p||!window.fetch)return;
    fetch('/auth.json',{cache:'no-store'}).then(function(r){return r.ok?r.json():null})
      .then(function(a){if(!a||a.ok!==false)return;
        p.className='pill down';p.textContent=a.signin?'SIGNED OUT':'ROBINHOOD DOWN';
        p.title=(a.detail||'')+(a.checked?' · checked '+a.checked:'')+' · '+(a.fix||'');})
      .catch(function(){});
  }
  document.addEventListener('DOMContentLoaded',function(){
    authPill();
    var btn=document.getElementById('theme');if(btn)btn.addEventListener('click',window.rhToggleTheme);
    sortBook(); period(); chart();
  });
  function sortBook(){
    var t=document.querySelector('table.book');if(!t)return;
    t.querySelectorAll('th[data-k]').forEach(function(th){
      th.addEventListener('click',function(){
        var k=th.getAttribute('data-k'),dir=th.getAttribute('data-dir')==='asc'?'desc':'asc';
        t.querySelectorAll('th[data-k]').forEach(function(x){x.removeAttribute('data-dir')});
        th.setAttribute('data-dir',dir);
        t.querySelectorAll('tbody.group').forEach(function(tb){
          var rows=[].slice.call(tb.querySelectorAll('tr.h'));
          rows.sort(function(a,b){
            var x=a.getAttribute('data-'+k),y=b.getAttribute('data-'+k);
            var nx=parseFloat(x),ny=parseFloat(y);
            var c=(!isNaN(nx)&&!isNaN(ny))?nx-ny:String(x).localeCompare(String(y));
            return dir==='asc'?c:-c;
          });
          var anchor=tb.querySelector('tr.pending');
          rows.forEach(function(r){var bar=r.nextElementSibling;tb.insertBefore(r,anchor);if(bar&&bar.classList.contains('hbar'))tb.insertBefore(bar,anchor)});
        });
      });
    });
  }
  function period(){
    var bs=document.querySelectorAll('.period button');
    bs.forEach(function(b){b.addEventListener('click',function(){
      bs.forEach(function(x){x.classList.toggle('on',x===b);x.setAttribute('aria-pressed',x===b)});
      document.querySelectorAll('.acct .chg').forEach(function(c){
        c.hidden=c.getAttribute('data-p')!==b.getAttribute('data-p')});
    })});
  }
  function chart(){
    var el=document.getElementById('chart-data');if(!el)return;
    var D=JSON.parse(el.textContent),box=document.getElementById('chart'),tip=document.getElementById('tip');
    var range='all',vs='iwn';
    function pick(sel,attr,set){
      document.querySelectorAll(sel).forEach(function(b){
        b.addEventListener('click',function(){
          set(b.getAttribute(attr));
          document.querySelectorAll(sel).forEach(function(x){x.classList.toggle('on',x===b)});
          draw();
        });
      });
    }
    pick('.range button','data-r',function(v){range=v});
    pick('.vsbtn button','data-vs',function(v){vs=v});
    function css(v){return getComputedStyle(root).getPropertyValue(v).trim()}
    var MON=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    function day(d){return MON[+d.slice(5,7)-1]+' '+(+d.slice(8,10))}
    function draw(){
      var n=D.dates.length,keep={'1w':6,'1m':22,'all':n}[range]||n,s=Math.max(0,n-keep);
      var dates=D.dates.slice(s),S={};
      // return in % from the start of the range
      ['book','spy','iwn'].forEach(function(k){
        var a=D[k].slice(s),b0=a[0];S[k]=a.map(function(v){return v/b0*100-100});
        var e=document.getElementById('lg-'+k);
        if(e){var v=S[k][S[k].length-1];e.textContent=fmt1(v);e.className=v>=0?'pos':'neg';}
      });
      // drawn at the box's own pixel size so it fills the card's height without
      // stretching the labels
      var W=Math.max(box.clientWidth,320)||640,H=Math.max(box.clientHeight,180)||230,
          L=0,R=8,T=10,B=26,all=[0].concat(S.book,S.spy,S.iwn);
      var lo=Math.min.apply(null,all),hi=Math.max.apply(null,all),pad=Math.max((hi-lo)*0.08,0.3);
      lo-=pad;hi+=pad;var m=dates.length;
      function x(i){return L+(W-L-R)*(m>1?i/(m-1):0.5)}
      function y(v){return T+(H-T-B)*(1-(v-lo)/(hi-lo))}
      var g='',ln=css('--line'),dim=css('--dim'),span=hi-lo;
      var step=span<=1.6?0.5:span<=8?1:span<=16?2:span<=40?5:10,ticks=[],wide=0;
      for(var v=Math.ceil(lo/step)*step;v<=hi;v+=step){
        var lab=Math.abs(v)<1e-9?'0%':(v>0?'+':'−')+(+Math.abs(v).toFixed(1))+'%';
        ticks.push([v,lab]);wide=Math.max(wide,lab.length);}
      // the plot starts just after the widest number (11px monospace, 6.65px a character)
      L=Math.ceil(wide*6.65)+6;
      ticks.forEach(function(k){var z=k[1]==='0%',yy=y(k[0]).toFixed(1);
        g+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+yy+'" y2="'+yy+'" stroke="'+(z?css('--mid'):ln)+'"'+
           (z?'':' stroke-dasharray="2 4"')+'/>'+
           '<text x="'+(L-6)+'" y="'+(+yy+4)+'" font-size="11" fill="'+dim+'" text-anchor="end">'+
           k[1]+'</text>';});
      // shaded: ahead of (green) or behind (red) the chosen benchmark
      var up=css('--up'),dn=css('--down'),M=S[vs];
      // a segment where the lines cross is split at the crossing, each part coloured alone
      function band(x0,b0,m0,x1,b1,m1){if(b0===m0&&b1===m1)return'';
        var ahead=b0+b1>=m0+m1;
        return '<path d="M'+x0+','+y(b0)+' L'+x1+','+y(b1)+' L'+x1+','+y(m1)+' L'+x0+','+y(m0)+
           ' Z" fill="'+(ahead?up:dn)+'" fill-opacity=".22"/>';}
      for(var i=0;i<m-1;i++){var d0=S.book[i]-M[i],d1=S.book[i+1]-M[i+1];
        if(d0*d1<0){var t=d0/(d0-d1),xc=x(i)+(x(i+1)-x(i))*t,vc=S.book[i]+(S.book[i+1]-S.book[i])*t;
          g+=band(x(i),S.book[i],M[i],xc,vc,vc)+band(xc,vc,vc,x(i+1),S.book[i+1],M[i+1]);}
        else g+=band(x(i),S.book[i],M[i],x(i+1),S.book[i+1],M[i+1]);}
      var lines=[['spy',css('--s6'),1.5],['iwn',css('--s4'),1.5],['book',css('--agent'),2.8]];
      lines.forEach(function(l){var p=S[l[0]].map(function(v,i){return x(i).toFixed(1)+','+y(v).toFixed(1)}).join(' ');
        g+='<polyline points="'+p+'" fill="none" stroke="'+l[1]+'" stroke-width="'+l[2]+'"'+
           ' stroke-linejoin="round" stroke-linecap="round"/>';});
      g+='<circle cx="'+x(m-1)+'" cy="'+y(S.book[m-1])+'" r="3.5" fill="'+css('--agent')+'"/>';
      // x labels: months over the whole range, days on 1W and 1M
      var lx=-99;
      if(range==='all'){dates.forEach(function(d,i){
          if((i===0||d.slice(5,7)!==dates[i-1].slice(5,7))&&x(i)-lx>40){lx=x(i);
            g+='<text x="'+x(i)+'" y="'+(H-6)+'" font-size="11" fill="'+dim+'">'+MON[+d.slice(5,7)-1]+'</text>';}});}
      else{[0,Math.floor((m-1)/2),m-1].forEach(function(i){g+='<text x="'+x(i)+'" y="'+(H-6)+'" font-size="11" fill="'+
          dim+'" text-anchor="'+(i===0?'start':i===m-1?'end':'middle')+'">'+day(dates[i])+'</text>'});}
      g+='<line id="cur" x1="0" x2="0" y1="'+T+'" y2="'+(H-B)+'" stroke="'+css('--accent')+'" stroke-dasharray="2 3" visibility="hidden"/>';
      box.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" role="img" aria-label="Book against SPY and IWN">'+g+'</svg>';
      var svg=box.querySelector('svg'),cur=svg.querySelector('#cur');
      svg.addEventListener('mousemove',function(ev){
        var r=svg.getBoundingClientRect(),px=(ev.clientX-r.left)/r.width*W;
        var i=Math.max(0,Math.min(m-1,Math.round((px-L)/(W-L-R)*(m-1)))),j=s+i;
        cur.setAttribute('x1',x(i));cur.setAttribute('x2',x(i));cur.setAttribute('visibility','visible');
        var h='<div class="muted">'+D.labels[j]+(D.rebuilt[j]?' · rebuilt':'')+'</div>'+
          '<div>Book '+fmtPct(S.book[i])+' · '+D.value[j]+'</div>';
        if(D.change[j])h+='<div>Day '+D.change[j]+'</div>';
        if(D.flow[j])h+='<div>'+D.flow[j]+'</div>';
        if(D.impact[j])h+='<div>Biggest move: '+D.impact[j]+'</div>';
        h+='<div class="muted">SPY '+fmtPct(S.spy[i])+' · IWN '+fmtPct(S.iwn[i])+'</div>';
        tip.innerHTML=h;tip.style.display='block';
        var bx=box.getBoundingClientRect(),left=(x(i)/W)*bx.width+12;
        if(left+tip.offsetWidth>bx.width)left=(x(i)/W)*bx.width-tip.offsetWidth-12;
        tip.style.left=left+'px';tip.style.top='8px';
      });
      svg.addEventListener('mouseleave',function(){tip.style.display='none';cur.setAttribute('visibility','hidden')});
    }
    function fmt1(v){return (v>=0?'+':'−')+Math.abs(v).toFixed(1)+'%'}
    function fmtPct(v){return (v>=0?'+':'−')+Math.abs(v).toFixed(2)+'%'}
    window.rhDraw=draw; draw();
    if(window.ResizeObserver){var last=box.clientWidth+'x'+box.clientHeight;
      new ResizeObserver(function(){var k=box.clientWidth+'x'+box.clientHeight;
        if(k!==last){last=k;draw();}}).observe(box);}
  }
})();
"""


def _e(s) -> str:
    return html.escape(str(s), quote=True)


# The run status on the right of every page's top bar (last run, next run, LIVE / DRY RUN).
# agent_web sets it once before writing the pages, so the analyst and stock pages carry the
# same status as the dashboard without each working it out.
STATUS = ""


# Dates for people (2026-12-24): files, plans and planner notes carry 2026-12-23; every page
# shows Dec 23, and adds the year only when it is not this one. Done once here, on the text
# and tooltips only, so links, form values, scripts and file paths keep the real date.
_SKIP_OR_TAG = re.compile(r"(<script\b.*?</script>|<style\b.*?</style>|<[^>]*>)", re.S)
_TITLE_ATTR = re.compile(r'(\btitle=")([^"]*)(")')
_ISO = r"(20\d\d)-([01]\d)-([0-3]\d)"
_RANGE = re.compile(r"(?<![\w/-])" + _ISO + r"\.\.(?:(20\d\d)-)?([01]\d)-([0-3]\d)(?![\w/-])")
_DATE = re.compile(r"(?<![\w/-])" + _ISO + r"(?![\w/-])")


def human_dates(text: str, today: datetime.date = None) -> str:
    """`text` (HTML) with ISO dates shown as 'Dec 23', or 'Dec 23, 2025' in another year."""
    this = (today or datetime.date.today()).year

    def one(y, m, d):
        try:
            day = datetime.date(int(y), int(m), int(d))
        except ValueError:
            return "%s-%s-%s" % (y, m, d)
        return day.strftime("%b %-d") + ("" if day.year == this else ", %d" % day.year)

    def plain(s):
        s = _RANGE.sub(lambda r: "%s to %s" % (one(*r.group(1, 2, 3)), one(
            r.group(4) or r.group(1), r.group(5), r.group(6))), s)
        return _DATE.sub(lambda r: one(*r.groups()), s)

    out = []
    for part in _SKIP_OR_TAG.split(text):
        if part.startswith(("<script", "<style")):
            out.append(part)
        elif part.startswith("<"):
            out.append(_TITLE_ATTR.sub(lambda r: r.group(1) + plain(r.group(2)) + r.group(3),
                                       part))
        else:
            out.append(plain(part))
    return "".join(out)


def page(title: str, active: str, body: str, *, base: str = "", status: str = "",
         crumb: str = "", refresh: bool = True, parents: list = None,
         context: str = "") -> str:
    """One page in the shell: sidebar, top bar, then `body`. `base` prefixes nav links for
    pages one level down (the analyst's).

    The top bar is one pattern on every page (2026-11-12): a home link, the trail of parent
    pages as links, the page name in bold, then a muted context (a date, a snapshot).
    `parents` is [(label, href)]; `crumb` is the page name, escaped by the caller.
    """
    trail = "".join('<a href="%s">%s</a> / ' % (_e(h), _e(l)) for l, h in parents or [])
    crumb_html = ('<a class="home" href="%sindex.html" title="Dashboard">⌂</a> / %s<b>%s</b>%s'
                  % (base, trail, crumb or _e(title),
                     ' <span class="muted">· %s</span>' % _e(context) if context else ""))
    nav = "".join('<a href="%s%s" class="%s" title="%s">%s<span class="lb">%s</span></a>'
                  % (base, href, "on" if key == active else "", label, icon, label)
                  for key, href, icon, label in NAV)
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">%(refresh)s
<title>%(title)s</title><style>%(css)s</style><script>%(js)s</script></head>
<body>%(silk)s<div class="shell">
<nav class="side"><span class="logo" role="img" aria-label="RH Agent" style="--logo:url(%(logo)s)"></span>
<span class="grow"></span><div class="navs">%(nav)s</div><span class="grow"></span>
<button id="theme" title="Toggle light and dark" aria-label="Toggle light and dark">%(theme_icon)s</button></nav>
<main><div class="top"><div class="crumb">%(crumb)s</div><div class="status">%(status)s</div></div>
%(body)s
</main></div></body></html>
""" % {"refresh": '\n<meta http-equiv="refresh" content="300">' if refresh else "",
       "title": human_dates(_e(title)), "css": CSS, "js": JS, "silk": SILK, "nav": nav, "crumb": crumb_html,
       "status": status or STATUS, "body": human_dates(body), "logo": LOGO_MASK,
       "theme_icon": THEME_ICON}
