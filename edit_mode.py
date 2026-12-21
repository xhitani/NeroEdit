"""Trim editor: shorten a finished clip from the interface. Run once to install."""
import glob, json, os, subprocess

DATA = os.environ.get("CLIPPER_DATA", "/data")


def find(jid, name):
    jid, name = os.path.basename(jid), os.path.basename(name)
    hits = glob.glob(os.path.join(DATA, "output", "**", glob.escape(jid), glob.escape(name)), recursive=True)
    return hits[0] if hits and name.endswith(".mp4") else None


def duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True).stdout.strip()
    return float(out) if out else 0.0


def register(app, ns=None):
    from flask import jsonify, request
    ns = ns or {}

    @app.post("/edit/trim")
    def edit_trim():
        d = request.get_json(silent=True) or {}
        src = find(str(d.get("jid", "")), str(d.get("name", "")))
        try:
            s, e = float(d.get("start")), float(d.get("end"))
        except (TypeError, ValueError):
            s = e = -1
        if request.headers.get("X-NeroEdit") != "1" or not src:
            return jsonify(error="Clip not found"), 400
        total = duration(src)
        if not (0 <= s < e <= total + 0.05) or e - s < 1:
            return jsonify(error=f"Pick a start and end inside the clip (it is {total:.1f}s long, minimum 1s)"), 400
        stem, n = os.path.splitext(src)[0].removesuffix("_edit"), 1
        out = f"{stem}_edit.mp4"
        while os.path.exists(out):
            n += 1
            out = f"{stem}_edit{n}.mp4"
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{s:.3f}", "-to", f"{min(e, total):.3f}", "-i", src,
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
                            "-movflags", "+faststart", out], capture_output=True, text=True)
        if r.returncode:
            return jsonify(error=r.stderr[-300:]), 500
        jid, fname = os.path.basename(str(d["jid"])), os.path.basename(out)
        try:   # also list it with the job's other clips
            job = ns["get_job"](jid) or {}
            clips = list(job.get("clips") or [])
            orig = next((c for c in clips if c.get("file") == os.path.basename(src)), {})
            new = dict(orig, file=fname, url=f"/files/{jid}/{fname}", title=f"{orig.get('title', 'Clip')} (trimmed)")
            if orig.get("start") is not None:
                new["end"] = round(float(orig["start"]) + min(e, total), 2)
                new["start"] = round(float(orig["start"]) + s, 2)
            ns["update_job"](jid, clips=clips + [new])
        except Exception as ex:  # noqa: BLE001
            print(f"[edit] saved but not listed ({ex})", flush=True)
        return jsonify(url=f"/files/{jid}/{fname}", name=fname)

    @app.after_request
    def edit_inject(resp):
        if resp.mimetype == "text/html" and resp.status_code == 200:
            resp.direct_passthrough = False
            resp.set_data(resp.get_data(as_text=True).replace("</body>", UI + "</body>"))
        return resp


UI = """
<style>
.act-row{display:grid;grid-auto-flow:column;grid-auto-columns:1fr;gap:8px;margin-top:8px}
.act-row button{margin:0!important;width:100%;padding:9px 6px!important;font:500 13px system-ui!important;border-radius:10px!important;
 background:#14141a!important;border:1px solid #24242d!important;color:#dcdbe1!important;cursor:pointer;transition:background .18s,border-color .18s}
.act-row button:hover{background:#1b1b23!important;border-color:#3a3948!important}
.act-row .yt-post{order:1}.act-row .up-post{order:2}.act-row .ed-btn{order:3}
dialog::backdrop{background:rgba(0,0,0,.72)}
dialog .yt-btn{background:#14141a;border:1px solid #24242d;color:#dcdbe1;border-radius:10px;padding:8px 14px;font:500 13px system-ui;cursor:pointer;transition:background .18s}
dialog .yt-btn:hover{background:#1b1b23}
dialog .yt-btn:disabled{opacity:.45;cursor:not-allowed}
#up-go,#ed-go,#so-go,#up-ks,#so-tt-save,#so-ig-save,#yt-go,#so-pick,#yt-pick{background:#d19a52!important;border-color:#d19a52!important;color:#08080b!important;font-weight:700}
dialog p{margin:10px 0;line-height:1.5}
dialog form{display:block}
dialog.ed-dlg{background:#0b0b0f;color:#dcdbe1;border:1px solid #24242d;border-radius:14px;padding:18px;width:min(380px,92vw);font:14px system-ui}
dialog.ed-dlg video{width:100%;max-height:60vh;background:#000;border-radius:10px}
dialog.ed-dlg a{color:#d19a52}
.ed-bar{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0}
</style>
<dialog class="ed-dlg" id="ed"><form method="dialog">
<video id="ed-v" controls></video>
<div class="ed-bar"><button type="button" class="yt-btn" id="ed-s">Start here</button><button type="button" class="yt-btn" id="ed-e">End here</button>
<button type="button" class="yt-btn" id="ed-p">Play selection</button><button type="button" class="yt-btn" id="ed-r">Reset</button></div>
<p id="ed-info"></p><p id="ed-m"></p>
<button type="button" class="yt-btn" id="ed-go">Save trimmed copy</button> <button class="yt-btn">Close</button></form></dialog>
<script>
(()=>{
const $=id=>document.getElementById(id),H={'Content-Type':'application/json','X-NeroEdit':'1'};
let clip,s=0,e=0,stopAt=null;
const info=()=>{$('ed-info').textContent='Keep '+s.toFixed(1)+'s to '+e.toFixed(1)+'s ('+(e-s).toFixed(1)+'s)'};
const v=()=>$('ed-v');
v().addEventListener('loadedmetadata',()=>{s=0;e=v().duration;info()});
v().addEventListener('timeupdate',()=>{if(stopAt!==null&&v().currentTime>=stopAt){v().pause();stopAt=null}});
$('ed-s').onclick=()=>{s=Math.min(v().currentTime,e-1);info()};
$('ed-e').onclick=()=>{e=Math.max(v().currentTime,s+1);info()};
$('ed-r').onclick=()=>{s=0;e=v().duration;info()};
$('ed-p').onclick=()=>{v().currentTime=s;stopAt=e;v().play()};
$('ed-go').onclick=async()=>{
  $('ed-go').disabled=true;$('ed-m').textContent='Saving...';
  try{const r=await fetch('/edit/trim',{method:'POST',headers:H,body:JSON.stringify({...clip,start:s,end:e})});
    const d=await r.json();
    if(d.url){const a=document.createElement('a');a.href=d.url;a.target='_blank';a.textContent='Open '+d.name;
      $('ed-m').textContent='Saved. ';$('ed-m').append(a,' Reload the job to see it in the list.')}
    else $('ed-m').textContent=d.error}
  catch(x){$('ed-m').textContent='Failed: '+x.message}
  $('ed-go').disabled=false};
setInterval(()=>{ // one tidy row of equal buttons under each clip
  document.querySelectorAll('.yt-post:not(.so-post)').forEach(y=>{
    if(y.closest('.act-row'))return;const r=document.createElement('div');r.className='act-row';y.before(r);r.append(y)});
  document.querySelectorAll('.up-post,.ed-btn,.so-post').forEach(b=>{
    if(b.closest('.act-row'))return;const y=b.parentElement&&b.parentElement.querySelector('.yt-post');
    if(y&&y.closest('.act-row'))y.closest('.act-row').append(b)});
  document.querySelectorAll('.act-row .yt-post:not(.so-post)').forEach(b=>{if(b.textContent==='Post to YouTube')b.textContent='YouTube'});
  document.querySelectorAll('.act-row .up-post').forEach(b=>{if(b.textContent==='Post everywhere')b.textContent='Post to all'})
},700);
fetch('/up/status').then(r=>r.json()).then(s=>{if(s.key)document.head.insertAdjacentHTML('beforeend','<style>.act-row .yt-post{display:none!important}</style>')}).catch(()=>{});
setInterval(()=>document.querySelectorAll('.yt-post:not(.so-post)').forEach(y=>{
  if(y.dataset.ed)return;y.dataset.ed=1;
  const b=document.createElement('button');b.type='button';b.className='yt-btn ed-btn';b.textContent='Trim';
  b.onclick=()=>{
    let card=y.parentElement;while(card&&card.querySelectorAll('video').length!==1)card=card.parentElement;
    const c=card&&card.querySelector('video');if(!c)return;
    const p=new URL(c.currentSrc||c.src,location.href).pathname.split('/').map(decodeURIComponent);
    clip={jid:p.at(-2),name:p.at(-1)};$('ed-m').textContent='';
    v().src='/files/'+encodeURIComponent(clip.jid)+'/'+encodeURIComponent(clip.name);$('ed').showModal()};
  y.after(b)}),1500);
})();
</script>
"""

if __name__ == "__main__":
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "podcast_app_directed.py")
    code = open(p, encoding="utf-8").read()
    anchor = "upload_post.register(app)\n"
    assert anchor in code, "Install upload_post.py first"
    if "edit_mode.register" not in code:
        open(p, "w", encoding="utf-8").write(
            code.replace(anchor, anchor + "import edit_mode\nedit_mode.register(app, globals())\n", 1))
    print("installed")
