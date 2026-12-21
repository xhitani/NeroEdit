"""Rebuild the football page in the podcast layout. Run once in /opt/NeroEdit."""
import re

NEW = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Football goals</title>
<style>
:root{color-scheme:dark;--bg:#000;--panel:#0b0b0f;--elev:#14141a;--line:#24242d;--fg:#dcdbe1;--mut:#8a8997;--acc:#d19a52;--bad:#d97a7a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 system-ui,sans-serif;-webkit-font-smoothing:antialiased}
header{border-bottom:1px solid var(--line);padding:16px 24px}
.wrap{max-width:1180px;margin:0 auto}
.top{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap}
h1{font-size:1.3rem;margin:0;display:flex;align-items:center;gap:10px}
.chip{font-size:.75rem;color:var(--mut);background:var(--elev);border:1px solid var(--line);border-radius:99px;padding:2px 10px;font-weight:500}
.jobs{display:flex;gap:6px;align-items:center;border:1px solid var(--line);border-radius:10px;padding:6px 10px;background:var(--panel);font-size:.75rem;color:var(--mut)}
.jobs input,.jobs select{width:120px}
.urlrow{display:flex;gap:12px;margin-top:14px}
input,select{padding:9px 11px;border:1px solid var(--line);border-radius:9px;background:var(--bg);color:var(--fg);font-size:.9rem;transition:border-color .18s}
input:hover,select:hover{border-color:#3a3948}
input[type=url]{flex:1;padding:13px 14px;background:var(--panel)}
input[type=number]{width:84px}
input[type=text]{width:100%}
input[type=checkbox],input[type=radio]{accent-color:var(--acc)}
:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
::placeholder{color:#6c6b79}
button{font:inherit;cursor:pointer;transition:filter .18s,background .18s}
button:hover:not(:disabled){filter:brightness(1.12)}
button:disabled{opacity:.45;cursor:not-allowed}
#go{background:var(--acc);color:#08080b;font-weight:700;border:0;border-radius:10px;padding:0 24px}
.stop{background:none;color:var(--bad);border:1px solid var(--bad);border-radius:9px;padding:8px 14px;margin-top:12px}
main{padding:28px 24px 64px}
.grid{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);gap:24px;align-items:start}
@media(max-width:900px){.grid{grid-template-columns:1fr}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:16px;box-shadow:inset 0 1px 0 rgba(255,255,255,.035),0 12px 32px rgba(0,0,0,.6)}
.tabs{display:flex;gap:4px;padding:10px 12px 0;border-bottom:1px solid var(--line)}
.tab{background:none;border:0;border-bottom:2px solid transparent;color:var(--mut);padding:10px 14px}
.tab.on{color:var(--acc);border-color:var(--acc)}
.pane{padding:20px;display:none;gap:16px;flex-direction:column}
.pane.on{display:flex}
.row{display:flex;gap:16px;flex-wrap:wrap}
label{display:flex;flex-direction:column;gap:6px;font-size:.8rem;color:var(--mut)}
label.inl{flex-direction:row;align-items:center;gap:8px;font-size:.9rem;color:var(--fg)}
.mon{padding:20px}
.mon small{color:var(--acc);letter-spacing:.06em;font-weight:600;font-size:.7rem}
#step{font-size:1.05rem;margin:6px 0 14px}
.bar{height:8px;background:var(--elev);border-radius:5px;overflow:hidden}
.bar>div{height:100%;background:var(--acc);width:0;transition:width .4s}
.err{color:var(--bad);white-space:pre-wrap;margin-top:10px}
.mut{color:var(--mut);font-size:.8rem}
details{margin-top:14px}
pre{white-space:pre-wrap;font-size:.78rem;color:var(--mut);margin:8px 0 0;max-height:240px;overflow:auto}
h2{font-size:1.15rem;margin:36px 0 12px}
.clips{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:16px}
.clip{padding:14px}
video{width:100%;aspect-ratio:9/16;background:#000;border-radius:10px;filter:brightness(.92)}
video:hover{filter:none}
.meta{font-size:.78rem;color:var(--mut);margin:8px 0}
.txt{font-size:.82rem;max-height:6em;overflow:auto;white-space:pre-wrap;color:var(--mut)}
a.dl{display:inline-block;margin:8px 14px 0 0;color:var(--acc);font-weight:600;font-size:.85rem}
.empty{padding:40px;text-align:center;color:var(--mut);border:1px dashed var(--line);border-radius:16px}
</style></head><body>
<header><div class="wrap">
  <div class="top">
    <h1>⚽ Football goals <span class="chip" id="state">Idle</span></h1>
    <div class="jobs">JOBS
      <select id="recent"><option value="">Recent IDs...</option></select>
      <input id="jobid" placeholder="Job ID"><button id="load" type="button" style="background:var(--elev);color:var(--fg);border:0;border-radius:7px;padding:6px 10px">Load</button>
    </div>
  </div>
  <div class="urlrow"><input id="url" type="url" placeholder="Paste a match or highlights URL..." autofocus><button id="go">Find goals</button></div>
</div></header>
<main><div class="wrap">
<div class="grid">
  <section class="card">
    <div class="tabs"><button class="tab on" data-t="p1">Detection</button><button class="tab" data-t="p2">Framing &amp; camera</button><button class="tab" data-t="p3">Overlay &amp; polish</button></div>
    <div class="pane on" id="p1">
      <div class="row">
        <label>Goals (max)<input id="count" type="number" min="1" max="30" value="5"></label>
        <label>Sensitivity<select id="sens"><option value="strict">Strict</option><option value="normal">Normal</option><option value="loose" selected>Loose</option></select></label>
        <label>Whisper<select id="whisper"><option value="tiny">tiny (fastest)</option><option value="base">base</option><option value="small" selected>small</option></select></label>
      </div>
      <label>Detect goals from<select id="detect"><option value="both" selected>Commentary + crowd (recommended)</option><option value="crowd">Crowd only (any language)</option></select></label>
      <div class="row">
        <label>Build-up before the goal (sec)<input id="lead" type="number" min="4" max="40" value="14"></label>
        <label>Celebration after (sec)<input id="tail" type="number" min="3" max="30" value="9"></label>
        <label>Order<select id="order"><option value="time">As they happened</option><option value="best">Best first</option></select></label>
      </div>
    </div>
    <div class="pane" id="p2">
      <label class="inl"><input type="radio" name="framing" value="follow" checked> Follow the action (9:16 crop)</label>
      <label class="inl"><input type="radio" name="framing" value="blur"> Blurred top and bottom (fit)</label>
      <label class="inl"><input type="radio" name="framing" value="bars"> Black bars (fit)</label>
      <label class="inl"><input type="checkbox" id="pro" checked> Pro camera: frame the player when the broadcast zooms in, stop chasing the ball</label>
      <label class="inl"><input type="checkbox" id="ball"> Also detect the ball (slow; needs ultralytics and a ball model)</label>
      <label class="inl"><input type="checkbox" id="debug"> Save a camera preview picture next to each clip</label>
    </div>
    <div class="pane" id="p3">
      <label class="inl"><input type="checkbox" id="goaltext" checked> Show “GOAL!” at the goal</label>
      <label>Extra text under it (optional)<input id="overlay" type="text" maxlength="60" placeholder="e.g. Messi 23'"></label>
      <label class="inl"><input type="checkbox" id="norm" checked> Even out loudness</label>
      <label class="inl"><input type="checkbox" id="fade" checked> Fade audio in and out</label>
      <label class="inl"><input type="checkbox" id="delsrc"> Delete the downloaded match when done (saves disk)</label>
      <p class="mut">Only use videos you own or have permission to reuse.</p>
    </div>
  </section>
  <aside class="card mon">
    <small>PIPELINE MONITOR</small>
    <div id="step">No active job</div>
    <div class="bar"><div id="fill"></div></div>
    <div class="err" id="err"></div>
    <button id="stop" class="stop" hidden>■ Stop job</button>
    <details id="evbox" hidden><summary class="mut">Everything it detected (GOAL marks the ones it cut)</summary><pre id="events"></pre></details>
  </aside>
</div>
<h2>Generated goal clips</h2>
<div class="empty" id="empty">No clips yet. Paste a match link above and click Find goals, or load a saved Job ID.</div>
<div class="clips" id="clips"></div>
</div></main>
<script>
const $ = id => document.getElementById(id);
function el(tag, attrs, ...kids){
  const e = document.createElement(tag);
  for(const [k, v] of Object.entries(attrs || {})){
    if(k === 'class') e.className = v; else if(k === 'text') e.textContent = v; else e.setAttribute(k, v);
  }
  for(const c of kids) e.append(c);
  return e;
}
document.querySelectorAll('.tab').forEach(t => t.onclick = () => {
  document.querySelectorAll('.tab,.pane').forEach(x => x.classList.remove('on'));
  t.classList.add('on'); $(t.dataset.t).classList.add('on');
});
let timer = null, jobId = null, shown = 0;
function recent(add){
  let ids = [];
  try{ ids = JSON.parse(localStorage.getItem('fbJobs') || '[]'); if(add){ ids = [add].concat(ids.filter(i => i !== add)).slice(0, 12); localStorage.setItem('fbJobs', JSON.stringify(ids)); } }catch(e){}
  $('recent').replaceChildren(el('option', {value:'', text:'Recent IDs...'}), ...ids.map(i => el('option', {value:i, text:i})));
}
recent();
$('recent').onchange = () => { if($('recent').value) $('jobid').value = $('recent').value; };
function finish(){ clearInterval(timer); $('go').disabled = false; $('stop').hidden = true; $('stop').disabled = false; $('stop').textContent = '■ Stop job'; }
function begin(id){
  clearInterval(timer); jobId = id; shown = 0; recent(id);
  $('clips').textContent = ''; $('err').textContent = ''; $('events').textContent = ''; $('evbox').hidden = true; $('empty').hidden = false;
  $('state').textContent = 'Running'; $('stop').hidden = false; $('fill').style.width = '0';
  timer = setInterval(poll, 1500); poll();
}
async function poll(){
  const r = await fetch('/api/jobs/' + jobId);
  if(!r.ok){ finish(); $('state').textContent = 'Idle'; $('step').textContent = 'Job not found'; return; }
  const j = await r.json();
  $('step').textContent = (j.title ? j.title + ' - ' : '') + j.step;
  $('fill').style.width = j.pct + '%';
  $('err').textContent = j.status === 'error' && !j.cancelled ? (j.step || '') : '';
  if(j.events && j.events.length){ $('evbox').hidden = false; $('events').textContent = j.events.join('\n'); }
  while(shown < j.clips.length){
    const c = j.clips[shown++];
    $('empty').hidden = true;
    const d = el('div', {class:'card clip'});
    d.append(el('video', {controls:'', preload:'metadata', src:c.url}));
    d.append(el('div', {class:'meta', text:c.title + ' | ' + c.start + 's-' + c.end + 's | score ' + c.score}));
    d.append(el('div', {class:'txt', text:c.reason + (c.text ? '\n\n' + c.text : '')}));
    d.append(el('a', {class:'dl', href:c.url, download:'', text:'Download MP4'}));
    if(c.debug) d.append(el('a', {class:'dl', href:c.debug, target:'_blank', text:'Camera preview'}));
    $('clips').append(d);
  }
  if(j.status === 'done' || j.status === 'error'){ finish(); $('state').textContent = j.status === 'done' ? 'Done' : 'Error'; }
}
$('load').onclick = () => { const v = $('jobid').value.trim(); if(v) begin(v); };
$('go').onclick = async () => {
  $('go').disabled = true; $('state').textContent = 'Starting'; $('step').textContent = 'Starting...';
  const body = {
    url: $('url').value, count: +$('count').value, detect: $('detect').value, sensitivity: $('sens').value,
    whisper: $('whisper').value, lead: +$('lead').value, tail: +$('tail').value, order: $('order').value,
    framing: document.querySelector('input[name=framing]:checked').value, ball: $('ball').checked,
    pro_camera: $('pro').checked, debug: $('debug').checked,
    goal_text: $('goaltext').checked, overlay: $('overlay').value, normalize: $('norm').checked,
    fade: $('fade').checked, delete_source: $('delsrc').checked
  };
  const r = await fetch('/api/football/jobs', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const j = await r.json();
  if(!r.ok){ $('state').textContent = 'Idle'; $('step').textContent = 'Could not start'; $('err').textContent = j.error; $('go').disabled = false; return; }
  begin(j.id);
};
$('stop').onclick = async () => {
  if(!jobId || !confirm('Stop this job? Clips that are already finished are kept.')) return;
  $('stop').disabled = true; $('stop').textContent = 'Stopping...';
  await fetch('/api/jobs/' + jobId + '/cancel', {method:'POST'});
};
</script></body></html>
'''

code = open("football.py", encoding="utf-8").read()
a = code.index('PAGE = r"""')
b = code.index('\n"""', a + 12) + 4
assert "</html>" in code[a:b], "page end not found, nothing changed"
open("football.py.bak_page", "w", encoding="utf-8").write(code)
open("football.py", "w", encoding="utf-8").write(code[:a] + 'PAGE = r"""' + NEW + '"""' + code[b:])
try:  # the old restyle patch would fight with the new page
    y = open("youtube_post.py", encoding="utf-8").read()
    y2 = re.sub(r'FOOTBALL = """.*?"""', 'FOOTBALL = ""', y, count=1, flags=re.S)
    open("youtube_post.py", "w", encoding="utf-8").write(y2)
except OSError:
    pass
print("done")
