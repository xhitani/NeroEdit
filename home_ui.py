"""Home page, sidebar collapse and light/dark switch. Install once: python3 home_ui.py"""
import json
import os
import re

from flask import Response, jsonify, request

PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>NeroEdit: Home</title><style>
:root{color-scheme:dark;--bg:#000;--panel:#0b0b0f;--elev:#14141a;--line:#24242d;--fg:#dcdbe1;--mut:#8a8997}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:28px 24px}
h1{font-size:1.4rem;margin:0 0 16px}
#q{width:100%;box-sizing:border-box;padding:13px 16px;border-radius:12px;border:1px solid var(--line);background:var(--panel);color:var(--fg);font:inherit}
#f{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 20px}
#f button{padding:7px 16px;border-radius:99px;border:1px solid var(--line);background:var(--elev);color:var(--fg);font:inherit;cursor:pointer}
#f button[aria-pressed=true]{background:#d19a52;border-color:#d19a52;color:#08080b;font-weight:600}
#g{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:16px}
#g .c{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden;color:inherit;text-decoration:none}
#g .c:hover,#g .c:focus-visible{border-color:#d19a52}
#g .v{aspect-ratio:16/10;background:var(--elev);display:flex;align-items:center;justify-content:center;color:var(--mut)}
#g .v video{width:100%;height:100%;object-fit:cover}
#g .i{padding:12px}#g .t{font-weight:600;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
#g .m{font-size:.8rem;color:var(--mut);margin-top:4px}
#g .done{color:#5fb37c}#g .running{color:#d19a52}#g .error,#g .interrupted{color:#d97a7a}
#e{color:var(--mut)}
</style></head><body><main>
<h1>Recent jobs</h1>
<input id="q" type="search" placeholder="Search jobs by title" aria-label="Search jobs by title">
<div id="f"></div><p id="e">Loading...</p><div id="g"></div>
</main><script>
const $=id=>document.getElementById(id);
const TABS={all:'All',done:'Done',running:'Running',failed:'Failed'};
const KIND={podcast:'Podcast',football:'Football',stream:'Stream',game:'Game'};
const LABEL={done:'Done',running:'Running',error:'Failed',interrupted:'Interrupted'};
const PATH={podcast:'/',football:'/football',stream:'/stream',game:'/game'};
const group=s=>s==='done'||s==='running'?s:'failed';
let jobs=[],pick='all',seen='';
const cache={};
const make=(tag,cls,text)=>{const e=document.createElement(tag);e.className=cls||'';e.textContent=text||'';return e};
function card(j){
  const key=JSON.stringify(j);
  if(cache[j.id]&&cache[j.id].key===key)return cache[j.id].el;
  const a=make('a','c');a.href=(PATH[j.kind]||'/')+'?job='+j.id;
  const v=make('div','v',j.thumb?'':'No clips');
  if(j.thumb){const m=make('video');m.muted=true;m.preload='metadata';m.dataset.yt='1';m.src=j.thumb+'#t=1';v.append(m)}
  const i=make('div','i'),t=make('div','t',j.title);t.title=j.title;
  const s=make('div','m '+j.status,LABEL[j.status]+(j.status==='running'?' '+j.pct+'%':''));
  const d=make('div','m',(KIND[j.kind]||j.kind)+', '+j.clips+(j.clips===1?' clip, ':' clips, ')+new Date(j.t*1000).toLocaleDateString());
  i.append(t,s,d);a.append(v,i);
  cache[j.id]={key,el:a};return a;
}
function draw(){
  const q=$('q').value.trim().toLowerCase();
  const found=jobs.filter(j=>j.title.toLowerCase().includes(q));
  $('f').replaceChildren(...Object.keys(TABS).map(k=>{
    const n=k==='all'?found.length:found.filter(j=>group(j.status)===k).length;
    const b=make('button','',TABS[k]+' '+n);b.type='button';b.setAttribute('aria-pressed',k===pick);
    b.onclick=()=>{pick=k;draw()};return b}));
  const rows=found.filter(j=>pick==='all'||group(j.status)===pick);
  $('e').textContent=rows.length?'':jobs.length?'No jobs match.':'No jobs yet. Start one from the sidebar.';
  $('g').replaceChildren(...rows.map(card));
}
async function load(){
  try{const r=await fetch('/api/home/jobs');if(!r.ok)throw 0;const t=await r.text();
    if(t!==seen){jobs=JSON.parse(t).jobs;seen=t;draw()}}
  catch(e){if(!seen)$('e').textContent='Could not load jobs. Check that NeroEdit is running, then reload.'}
}
$('q').oninput=draw;load();setInterval(load,5000);
</script></body></html>"""

SNIPPET = r"""<style>
#ne-min{position:fixed;top:12px;left:178px;z-index:100000;width:32px;height:32px;border-radius:8px;border:1px solid #24242d;background:#14141a;color:#dcdbe1;cursor:pointer;font-size:16px}
#yt-side #ne-theme{display:flex;justify-content:space-between;align-items:center;padding:10px;border:0;border-radius:8px;background:none;color:#b5b4bf;font:inherit;cursor:pointer}
#ne-theme i{width:32px;height:18px;border-radius:9px;background:#34333f;position:relative}
#ne-theme i::after{content:'';position:absolute;top:2px;left:2px;width:14px;height:14px;border-radius:50%;background:#fff}
#ne-theme[aria-checked=true] i{background:#d19a52}
#ne-theme[aria-checked=true] i::after{left:16px}
html[data-min] body{padding-left:52px!important}
html[data-min] #yt-side{display:none!important}
html[data-min] #ne-min{left:10px}
html[data-light]{color-scheme:light;--bg:#f6f6f8;--panel:#fff;--elev:#ececf1;--line:#d8d8e0;--fg:#1c1c22;--mut:#5f5e6b}
html[data-light] body{background:#f6f6f8;color:#1c1c22}
html[data-light] .card,html[data-light] main .bg-panel{box-shadow:none}
html[data-light] #yt-side{background:#ececf1;border-color:#d8d8e0}
html[data-light] #yt-side :is(b,a,.so,#ne-theme,.rj-r,.rj-k){color:#1c1c22}
html[data-light] #yt-side :is(a:hover,a.on,.so:hover,.rj-r:hover,.rj-on){background:#fff}
html[data-light] #ne-min{background:#fff;color:#1c1c22;border-color:#d8d8e0}
html[data-light] body [class*="bg-canvas"]{background-color:#f6f6f8!important}
html[data-light] body [class*="bg-panel"]{background-color:#fff!important}
html[data-light] body :is([class*="bg-elevated"],[class*="bg-zinc-8"]){background-color:#ececf1!important}
html[data-light] body [class*="border-hairline"]{border-color:#d8d8e0!important}
html[data-light] body :is([class*="text-zinc-1"],[class*="text-zinc-2"],[class*="text-zinc-3"]){color:#1c1c22!important}
html[data-light] body :is([class*="text-zinc-4"],[class*="text-zinc-5"]){color:#5f5e6b!important}
html[data-light] body [class*="text-amber-"]{color:#8a5d18!important}
html[data-light] body [class*="text-emerald-"]{color:#1e7a46!important}
html[data-light] body [class*="text-red-"]{color:#b23b3b!important}
@media(max-width:800px){#ne-min{display:none}html[data-min] body{padding-left:0!important}html[data-min] #yt-side{display:flex!important}}
</style>
<script id="ne-ui">(()=>{
if(window.top!==window.self)return;
const R=document.documentElement;
const save=(k,on)=>{document.cookie=k+'='+(on?1:0)+';path=/;max-age=31536000;samesite=lax'};
let tries=0;const w=setInterval(()=>{
  const s=document.getElementById('yt-side');
  if(!s){if(++tries>20)clearInterval(w);return}
  clearInterval(w);
  const b=document.createElement('button');b.type='button';b.id='ne-min';b.textContent='\u2630';
  const label=()=>{b.title=R.hasAttribute('data-min')?'Show sidebar':'Hide sidebar';b.setAttribute('aria-label',b.title)};
  b.onclick=()=>{save('neMin',R.toggleAttribute('data-min'));label()};label();
  document.body.appendChild(b);
  const h=document.createElement('a');h.href='/home';h.textContent='Home';if(location.pathname==='/home')h.className='on';
  const t=document.createElement('button');t.type='button';t.id='ne-theme';t.setAttribute('role','switch');t.innerHTML='<span>Dark mode</span><i></i>';
  const sync=()=>t.setAttribute('aria-checked',!R.hasAttribute('data-light'));
  t.onclick=()=>{save('neLight',R.toggleAttribute('data-light'));sync()};sync();
  s.querySelector('b').after(t,h);
},200);
})();</script>"""


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def register(app, out_dir, running):
    import accounts
    accounts.PAGES += ("/home", "/api/home/jobs")      # every account may use these

    @app.route("/home")
    def home_page():
        return Response(PAGE, mimetype="text/html; charset=utf-8")

    @app.route("/api/home/jobs")
    def home_jobs():
        rows = []
        for jid in os.listdir(out_dir):
            if not re.fullmatch(r"[0-9a-f]{8}", jid) or not accounts.owns(jid):
                continue
            meta = os.path.join(out_dir, jid, "meta.json")
            m, ui = _read(meta), _read(os.path.join(out_dir, jid, "ui.json"))
            if not m or ui.get("hidden"):
                continue
            status = m.get("status") or ""
            if status in ("queued", "running"):
                status = "running" if jid in running else "interrupted"
            elif status == "error" and m.get("cancelled"):
                status = "interrupted"
            elif status not in ("done", "interrupted"):
                status = "error"
            title = str(ui.get("name") or m.get("title") or "").strip()
            if not title or re.match(r"https?://", title, re.I):
                title = "Untitled job"
            clips, thumb = m.get("clips") or [], ""
            for c in clips:
                url = c.get("url") or (c.get("file") and "/files/%s/%s" % (jid, c["file"])) or ""
                name = url.split("?")[0].rsplit("/", 1)[-1]
                if name and os.path.isfile(os.path.join(out_dir, jid, name)):
                    thumb = url
                    break
            rows.append({
                "id": jid, "title": title[:200], "status": status, "pct": m.get("pct") or 0,
                "kind": "football" if m.get("kind") == "football" else m.get("layout") or "podcast",
                "clips": len(clips), "thumb": thumb, "t": m.get("created") or os.path.getmtime(meta),
            })
        rows.sort(key=lambda r: r["t"], reverse=True)
        return jsonify(jobs=rows)

    @app.after_request
    def home_inject(resp):
        if request.path in ("/login", "/signup"):
            if resp.status_code == 302 and resp.headers.get("Location") == "/":
                resp.headers["Location"] = "/home"          # open Home after signing in
            return resp
        if resp.status_code == 200 and resp.mimetype == "text/html":
            resp.direct_passthrough = False
            html = resp.get_data(as_text=True)
            attrs = ((" data-light" if request.cookies.get("neLight") == "1" else "")
                     + (" data-min" if request.cookies.get("neMin") == "1" else ""))
            html = html.replace("<html", "<html" + attrs, 1)
            i = html.rfind("</body>")
            if i != -1 and 'id="ne-ui"' not in html:
                html = html[:i] + SNIPPET + html[i:]
            resp.set_data(html)
        return resp


if __name__ == "__main__":
    app_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "podcast_app_directed.py")
    with open(app_file, encoding="utf-8") as f:
        code = f.read()
    anchor = "edit_mode.register(app, globals())\n"
    if "home_ui.register" in code:
        print("HOME UI already installed")
    else:
        assert code.count(anchor) == 1, "Start line not found, nothing changed"
        with open(app_file + ".bak-home", "w", encoding="utf-8") as f:
            f.write(code)
        with open(app_file, "w", encoding="utf-8") as f:
            f.write(code.replace(anchor, anchor + "import home_ui\nhome_ui.register(app, OUT_DIR, _RUNNING)\n"))
        print("HOME UI installed")
