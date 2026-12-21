"""Post a clip to many social networks at once through Upload-Post. Run once to install."""
import glob, json, os, time, urllib.error, urllib.parse, urllib.request, uuid

DATA = os.environ.get("CLIPPER_DATA", "/data")
KEYFILE, LOG = os.path.join(DATA, "uploadpost.json"), os.path.join(DATA, "posts.json")
API = "https://api.upload-post.com/api"
PLATFORMS = ("tiktok", "instagram", "youtube", "facebook", "linkedin", "threads", "bluesky")


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, obj):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(obj, f)


def call(path, key, params=None, data=None, headers=None, timeout=60):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    h = dict(headers or {}, Authorization="Apikey " + key)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, h), timeout=timeout) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Upload-Post said {e.code}: " + e.read().decode(errors="replace")[:300])
    return json.loads(body) if body.strip() else {}


def multipart(fields, filename, content):
    b = uuid.uuid4().hex
    out = b""
    for k, v in fields:
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    out += (f'--{b}\r\nContent-Disposition: form-data; name="video"; filename="{filename}"\r\n'
            f"Content-Type: video/mp4\r\n\r\n").encode() + content + f"\r\n--{b}--\r\n".encode()
    return out, {"Content-Type": "multipart/form-data; boundary=" + b}


def profile_info(key):
    users = call("/uploadposts/users", key).get("profiles") or []
    names = [u.get("username") for u in users if isinstance(u, dict) and u.get("username")]
    if not names:
        raise RuntimeError("No profile found. Create one on upload-post.com and connect your accounts there.")
    prof = call(f"/uploadposts/users/{urllib.parse.quote(names[0])}", key)
    socials = ((prof or {}).get("profile") or {}).get("social_accounts") or {}
    return names[0], [p for p in PLATFORMS if isinstance(socials.get(p), dict)]


def fields_for(platforms, caption, privacy, user):
    title = caption.strip()[:100] or "Check this out"
    f = [("user", user), ("title", title), ("async_upload", "true")] + [("platform[]", p) for p in platforms]
    if "tiktok" in platforms:
        f += [("tiktok_title", caption), ("post_mode", "MEDIA_UPLOAD")]   # lands in TikTok drafts
    if "instagram" in platforms:
        f += [("instagram_title", caption), ("media_type", "REELS")]
    if "youtube" in platforms:
        f += [("youtube_title", title[:100]), ("youtube_description", caption), ("privacyStatus", privacy)]
    if "facebook" in platforms:
        f += [("facebook_title", title), ("facebook_description", caption), ("facebook_media_type", "REELS")]
    if "linkedin" in platforms:
        f += [("linkedin_title", title), ("linkedin_description", caption)]
    if "threads" in platforms:
        f += [("threads_title", caption)]
    if "bluesky" in platforms:
        f += [("bluesky_title", title), ("bluesky_description", caption)]
    return f


def register(app):
    from flask import jsonify, request

    def ours():
        return request.headers.get("X-NeroEdit") == "1"

    def key():
        return (load(KEYFILE, {}).get("key") or "")

    @app.get("/up/status")
    def up_status():
        k = key()
        if not k:
            return jsonify(key=False, connected=[])
        try:
            user, connected = profile_info(k)
        except RuntimeError as e:
            return jsonify(key=True, connected=[], error=str(e))
        return jsonify(key=True, profile=user, connected=connected)

    @app.post("/up/key")
    def up_key():
        k = str((request.get_json(silent=True) or {}).get("key", "")).strip()
        if not ours() or not k:
            return jsonify(error="Paste your Upload-Post API key"), 400
        try:
            user, connected = profile_info(k)
        except RuntimeError as e:
            return jsonify(error=str(e)), 400
        save(KEYFILE, {"key": k})
        return jsonify(profile=user, connected=connected)

    @app.post("/up/post")
    def up_post():
        d = request.get_json(silent=True) or {}
        jid, name = (os.path.basename(str(d.get(k, ""))) for k in ("jid", "name"))
        found = glob.glob(os.path.join(DATA, "output", "**", glob.escape(jid), glob.escape(name)), recursive=True)
        plats = [p for p in d.get("platforms", []) if p in PLATFORMS]
        if not ours() or not name.endswith(".mp4") or not found or not plats or not key():
            return jsonify(error="Missing clip, platform or key"), 400
        privacy = d.get("privacy") if d.get("privacy") in ("private", "unlisted", "public") else "private"
        try:
            user, _ = profile_info(key())
            with open(found[0], "rb") as f:
                body, hdr = multipart(fields_for(plats, str(d.get("caption") or ""), privacy, user), name, f.read())
            out = call("/upload", key(), data=body, headers=hdr, timeout=300)
        except (OSError, RuntimeError) as e:
            return jsonify(error=str(e)), 502
        rid = str(out.get("request_id") or "")
        log = load(LOG, [])
        log.insert(0, {"t": int(time.time()), "name": name, "platforms": plats, "request_id": rid})
        save(LOG, log[:200])
        return jsonify(request_id=rid)

    @app.get("/up/result")
    def up_result():
        try:
            data = call("/uploadposts/status", key(), {"request_id": request.args.get("id", "")}, timeout=30)
        except RuntimeError as e:
            return jsonify(error=str(e)), 502
        res = [{"platform": r.get("platform"), "ok": r.get("success"), "msg": r.get("message") or r.get("error") or ""}
               for r in data.get("results") or [] if isinstance(r, dict)]
        return jsonify(status=data.get("status") or "unknown", results=res)

    @app.get("/up/posts")
    def up_posts():
        return jsonify(load(LOG, []))

    @app.after_request
    def up_inject(resp):
        if resp.mimetype == "text/html" and resp.status_code == 200:
            resp.direct_passthrough = False
            resp.set_data(resp.get_data(as_text=True).replace("</body>", UI + "</body>"))
        return resp


UI = """
<style>
.so-post{display:none!important}
.up-post{margin:8px 0 0 8px;padding:4px 10px;font-size:12px}
dialog.up-dlg{background:#0b0b0f;color:#dcdbe1;border:1px solid #24242d;border-radius:14px;padding:20px;width:min(400px,90vw);font:14px system-ui}
dialog.up-dlg input[type=password],dialog.up-dlg textarea,dialog.up-dlg select{width:100%;box-sizing:border-box;margin:6px 0 12px;padding:8px;background:#14141a;color:#dcdbe1;border:1px solid #24242d;border-radius:8px;font:inherit}
dialog.up-dlg a{color:#d19a52}
.up-list label{display:inline-flex;gap:6px;margin:0 14px 8px 0;text-transform:capitalize}
.up-row{padding:6px 0;border-top:1px solid #24242d;font-size:13px}
</style>
<dialog class="up-dlg" id="up-key"><form method="dialog">
<p>Post to TikTok, Instagram, YouTube, Facebook, LinkedIn, Threads and Bluesky with one key. At <a href="https://www.upload-post.com" target="_blank">upload-post.com</a> create an account, connect your social accounts there, and copy your API key.</p>
API key<input id="up-k" type="password" autocomplete="off"><p id="up-km"></p>
<button type="button" class="yt-btn" id="up-ks">Save</button> <button class="yt-btn">Close</button></form></dialog>
<dialog class="up-dlg" id="up-post"><form method="dialog">
<b>Post everywhere</b><p class="up-list" id="up-pl"></p>Caption<textarea id="up-cap" rows="3"></textarea>
YouTube visibility<select id="up-priv"><option value="private">Private</option><option value="unlisted">Unlisted</option><option value="public">Public</option></select>
<p id="up-pm"></p><button type="button" class="yt-btn" id="up-go">Post</button> <button class="yt-btn">Close</button></form></dialog>
<dialog class="up-dlg" id="up-list"><form method="dialog"><b>Posted from NeroEdit</b><div id="up-rows"></div><p></p><button class="yt-btn">Close</button></form></dialog>
<script>
(()=>{
const $=id=>document.getElementById(id),H={'Content-Type':'application/json','X-NeroEdit':'1'};
const send=(u,b)=>fetch(u,{method:'POST',headers:H,body:JSON.stringify(b)}).then(r=>r.json().then(d=>({ok:r.ok,d})));
const txt=(t,s)=>{const e=document.createElement('div');e.className='up-row';e.textContent=t;s.append(e)};
let clip;
const w=setInterval(()=>{const dlg=$('so-acc-dlg');if(!dlg)return;clearInterval(w);
  const f=dlg.querySelector('form'),close=f.querySelector('button:last-child');
  for(const [label,id,fn] of [['Upload-Post key (TikTok, Instagram, more)','up-row-k',()=>{dlg.close();$('up-key').showModal()}],['Posted from NeroEdit','up-row-p',showPosted]]){
    const r=document.createElement('div');r.className='so-row';r.append(label);
    const b=document.createElement('button');b.type='button';b.className='yt-btn';b.id=id;b.textContent=id==='up-row-k'?'Set key':'View';b.onclick=fn;r.append(b);close.before(r)}
},300);
async function showPosted(){
  $('so-acc-dlg').close();$('up-rows').textContent='';$('up-list').showModal();
  const log=await fetch('/up/posts').then(r=>r.json());
  if(!log.length)txt('Nothing posted yet.',$('up-rows'));
  for(const p of log.slice(0,15)){
    const row=document.createElement('div');row.className='up-row';
    row.textContent=new Date(p.t*1000).toLocaleString()+' · '+p.name+' · '+p.platforms.join(', ');$('up-rows').append(row);
    if(p.request_id)fetch('/up/result?id='+p.request_id).then(r=>r.json()).then(d=>{
      row.append(document.createElement('br'));
      row.append(d.error?d.error:(d.status+(d.results||[]).map(x=>' | '+x.platform+': '+(x.ok?'ok':(x.msg||'failed'))).join('')))})}
}
$('up-ks').onclick=async()=>{$('up-km').textContent='Checking...';
  const r=await send('/up/key',{key:$('up-k').value});
  $('up-km').textContent=r.ok?'Saved. Connected: '+(r.d.connected.join(', ')||'none yet, connect accounts on upload-post.com'):r.d.error;
  if(r.ok)$('up-k').value=''};
setInterval(()=>document.querySelectorAll('.yt-post:not(.so-post)').forEach(y=>{
  if(y.dataset.up)return;y.dataset.up=1;
  const b=document.createElement('button');b.type='button';b.className='yt-btn up-post';b.textContent='Post everywhere';
  b.onclick=async()=>{
    let card=y.parentElement;while(card&&card.querySelectorAll('video').length!==1)card=card.parentElement;
    const v=card&&card.querySelector('video');if(!v)return;
    const p=new URL(v.currentSrc||v.src,location.href).pathname.split('/').map(decodeURIComponent);
    clip={jid:p.at(-2),name:p.at(-1)};
    $('up-cap').value=clip.name.replace(/^[0-9]+_|[.]mp4$/g,'').replace(/_/g,' ');
    $('up-pm').textContent='';$('up-pl').textContent='Loading...';$('up-post').showModal();
    const s=await fetch('/up/status').then(r=>r.json());
    $('up-pl').textContent='';
    if(!s.key){$('up-pl').textContent='Add your Upload-Post key in Accounts first.';return}
    if(s.error||!s.connected.length){$('up-pl').textContent=s.error||'No connected accounts yet. Connect them on upload-post.com.';return}
    for(const n of s.connected){const l=document.createElement('label'),c=document.createElement('input');
      c.type='checkbox';c.value=n;c.checked=true;l.append(c,n);$('up-pl').append(l)}};
  y.after(b)}),1500);
$('up-go').onclick=async()=>{
  const platforms=[...document.querySelectorAll('#up-pl input:checked')].map(i=>i.value);
  if(!platforms.length){$('up-pm').textContent='Choose at least one.';return}
  $('up-go').disabled=true;$('up-pm').textContent='Uploading...';
  try{
    const r=await send('/up/post',{...clip,platforms,caption:$('up-cap').value,privacy:$('up-priv').value});
    if(!r.ok){$('up-pm').textContent=r.d.error}
    else{$('up-pm').textContent='Sent. Checking...';
      for(let i=0;i<8;i++){await new Promise(z=>setTimeout(z,4000));
        const d=await fetch('/up/result?id='+r.d.request_id).then(x=>x.json());
        $('up-pm').textContent=d.error||(d.status+(d.results||[]).map(x=>' | '+x.platform+': '+(x.ok?'ok':(x.msg||'working'))).join(''));
        if(['completed','failed','success'].includes(d.status))break}}
  }catch(e){$('up-pm').textContent='Failed: '+e.message}
  $('up-go').disabled=false};
})();
</script>
"""

if __name__ == "__main__":
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "podcast_app_directed.py")
    code = open(p, encoding="utf-8").read()
    anchor = "social_post.register(app)\n"
    assert anchor in code, "Install social_post.py first"
    if "upload_post.register" not in code:
        open(p, "w", encoding="utf-8").write(code.replace(anchor, anchor + "import upload_post\nupload_post.register(app)\n", 1))
    print("installed")
