"""TikTok and Instagram posting from the NeroEdit interface. Run once to install."""
import glob, json, os, secrets, time, urllib.error, urllib.parse, urllib.request

DATA = os.environ.get("CLIPPER_DATA", "/data")
TT_CLIENT, TT_TOKEN, IG = (os.path.join(DATA, n) for n in
                           ("tiktok_client.json", "tiktok_token.json", "instagram.json"))
TT_REDIRECT = "http://localhost:5000/tiktok/callback"
STATES = set()


def save(path, obj):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(obj, f)


def load(path):
    with open(path) as f:
        return json.load(f)


def call(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data, headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(e.read().decode(errors="replace")[:400])
    return json.loads(body) if body.strip() else {}


def tt_form(url, fields):
    return call(url, urllib.parse.urlencode(fields).encode(),
                {"Content-Type": "application/x-www-form-urlencoded"})


def tt_access():
    t, c = load(TT_TOKEN), load(TT_CLIENT)
    if t["expires"] < time.time() + 60:
        n = tt_form("https://open.tiktokapis.com/v2/oauth/token/",
                    dict(c, grant_type="refresh_token", refresh_token=t["refresh_token"]))
        t.update(access_token=n["access_token"], refresh_token=n.get("refresh_token", t["refresh_token"]),
                 expires=time.time() + n["expires_in"])
        save(TT_TOKEN, t)
    return t["access_token"]


def tt_upload(path):
    """Sends the clip to the TikTok app's drafts; you press Post inside TikTok."""
    size = os.path.getsize(path)
    if size > 64 * 1024 * 1024:
        raise RuntimeError("This clip is over 64 MB, too big for a single TikTok upload")
    init = call("https://open.tiktokapis.com/v2/post/publish/inbox/video/init/",
                json.dumps({"source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                            "chunk_size": size, "total_chunk_count": 1}}).encode(),
                {"Authorization": "Bearer " + tt_access(), "Content-Type": "application/json; charset=UTF-8"})
    d = init.get("data") or {}
    if not d.get("upload_url"):
        raise RuntimeError(str(init)[:300])
    with open(path, "rb") as f:
        call(d["upload_url"], f.read(),
             {"Content-Type": "video/mp4", "Content-Range": f"bytes 0-{size - 1}/{size}"}, "PUT")


def ig_upload(path, caption):
    c = load(IG)
    tok, uid = c["token"], c["user_id"]
    with open(path, "rb") as f:
        video = f.read()
    q = urllib.parse.urlencode({"media_type": "REELS", "upload_type": "resumable",
                                "caption": caption[:2000], "access_token": tok})
    cont = call(f"https://graph.instagram.com/{uid}/media?{q}", b"", method="POST")
    cid = cont["id"]
    call(cont.get("uri") or f"https://rupload.facebook.com/ig-api-upload/v21.0/{cid}", video,
         {"Authorization": "OAuth " + tok, "offset": "0", "file_size": str(len(video))}, "POST")
    for _ in range(60):
        s = call(f"https://graph.instagram.com/{cid}?" + urllib.parse.urlencode(
            {"fields": "status_code", "access_token": tok})).get("status_code")
        if s == "FINISHED":
            break
        if s in ("ERROR", "EXPIRED"):
            raise RuntimeError("Instagram could not process the video")
        time.sleep(5)
    call(f"https://graph.instagram.com/{uid}/media_publish?" + urllib.parse.urlencode(
        {"creation_id": cid, "access_token": tok}), b"", method="POST")


def register(app):
    from flask import jsonify, redirect, request

    def ours():
        return request.headers.get("X-NeroEdit") == "1"

    @app.get("/social/status")
    def so_status():
        return jsonify(tiktok={"client": os.path.isfile(TT_CLIENT), "connected": os.path.isfile(TT_TOKEN)},
                       instagram={"connected": os.path.isfile(IG)})

    @app.post("/social/tiktok/client")
    def so_tt_client():
        d = request.get_json(silent=True) or {}
        if not ours() or not d.get("client_key") or not d.get("client_secret"):
            return jsonify(error="Missing key or secret"), 400
        save(TT_CLIENT, {"client_key": d["client_key"].strip(), "client_secret": d["client_secret"].strip()})
        return jsonify(ok=True)

    @app.post("/social/instagram")
    def so_ig():
        d = request.get_json(silent=True) or {}
        if not ours() or not d.get("token") or not str(d.get("user_id", "")).isdigit():
            return jsonify(error="Need the access token and the numeric account ID"), 400
        save(IG, {"token": d["token"].strip(), "user_id": str(d["user_id"])})
        return jsonify(ok=True)

    @app.get("/tiktok/connect")
    def so_tt_connect():
        state = secrets.token_urlsafe(16)
        STATES.add(state)
        q = {"client_key": load(TT_CLIENT)["client_key"], "scope": "user.info.basic,video.upload",
             "response_type": "code", "redirect_uri": TT_REDIRECT, "state": state}
        return redirect("https://www.tiktok.com/v2/auth/authorize/?" + urllib.parse.urlencode(q))

    @app.get("/tiktok/callback")
    def so_tt_callback():
        if request.args.get("state") not in STATES or not request.args.get("code"):
            return "Sign-in was cancelled or expired. Go back and try again.", 400
        STATES.discard(request.args["state"])
        t = tt_form("https://open.tiktokapis.com/v2/oauth/token/",
                    dict(load(TT_CLIENT), code=request.args["code"], grant_type="authorization_code",
                         redirect_uri=TT_REDIRECT))
        if "access_token" not in t:
            return "TikTok refused the sign-in: " + str(t)[:300], 400
        t["expires"] = time.time() + t["expires_in"]
        save(TT_TOKEN, t)
        return redirect("/")

    @app.post("/social/post")
    def so_post():
        d = request.get_json(silent=True) or {}
        jid, name = (os.path.basename(str(d.get(k, ""))) for k in ("jid", "name"))
        found = glob.glob(os.path.join(DATA, "output", "**", glob.escape(jid), glob.escape(name)), recursive=True)
        if not ours() or not name.endswith(".mp4") or not found or d.get("platform") not in ("tiktok", "instagram"):
            return jsonify(error="Clip not found"), 400
        try:
            if d["platform"] == "tiktok":
                tt_upload(found[0])
                return jsonify(msg="Sent to your TikTok drafts. Open the TikTok app, finish the caption and post.")
            ig_upload(found[0], str(d.get("caption") or ""))
            return jsonify(msg="Posted to Instagram as a Reel.")
        except (OSError, KeyError, RuntimeError, ValueError) as e:
            return jsonify(error=str(e)), 502

    @app.after_request
    def so_inject(resp):
        if resp.mimetype == "text/html" and resp.status_code == 200:
            resp.direct_passthrough = False
            resp.set_data(resp.get_data(as_text=True).replace("</body>", UI + "</body>"))
        return resp


UI = """
<style>
#yt-side .so{padding:10px;border:0;border-radius:8px;background:none;color:#b5b4bf;text-align:left;font:inherit;cursor:pointer}
#yt-side .so:hover{background:#14141a;color:#e4e3e8}
#yt-main,#so-ttb,#so-igb{display:none!important}
#so-acc{margin-top:auto;border-top:1px solid #24242d;border-radius:0 0 8px 8px}
.so-row{display:flex;justify-content:space-between;align-items:center;padding:8px 0}
.so-post{margin:8px 0 0 8px}
dialog.so-dlg{background:#0b0b0f;color:#dcdbe1;border:1px solid #24242d;border-radius:14px;padding:20px;width:min(380px,90vw);font:14px system-ui}
dialog.so-dlg input,dialog.so-dlg textarea{width:100%;box-sizing:border-box;margin:6px 0 12px;padding:8px;background:#14141a;color:#dcdbe1;border:1px solid #24242d;border-radius:8px;font:inherit}
dialog.so-dlg a{color:#d19a52}
</style>
<dialog class="so-dlg" id="so-acc-dlg"><form method="dialog"><b>Accounts</b>
<div class="so-row">YouTube<button type="button" class="yt-btn" id="so-r-yt"></button></div>
<div class="so-row">TikTok<button type="button" class="yt-btn" id="so-r-tt"></button></div>
<div class="so-row">Instagram<button type="button" class="yt-btn" id="so-r-ig"></button></div>
<button class="yt-btn">Close</button></form></dialog>
<dialog class="so-dlg" id="so-tt"><form method="dialog">
<p>One-time TikTok setup. At <a href="https://developers.tiktok.com" target="_blank">developers.tiktok.com</a> create an app, add the <b>Content Posting API</b> with the <b>video.upload</b> scope, and register this redirect address:</p>
<p><code>http://localhost:5000/tiktok/callback</code></p>
Client key<input id="so-ttk" autocomplete="off">Client secret<input id="so-tts" type="password" autocomplete="off">
<button type="button" class="yt-btn" id="so-tt-save">Save and sign in</button> <button class="yt-btn">Close</button></form></dialog>
<dialog class="so-dlg" id="so-ig"><form method="dialog">
<p>One-time Instagram setup. You need a <b>Business or Creator</b> account. In your app at <a href="https://developers.facebook.com" target="_blank">developers.facebook.com</a>, use Instagram API setup, add your account, click Generate token, and copy the token and the account ID shown there.</p>
Access token<input id="so-igt" type="password" autocomplete="off">Account ID (numbers)<input id="so-igi" autocomplete="off">
<p id="so-igm"></p><button type="button" class="yt-btn" id="so-ig-save">Save</button> <button class="yt-btn">Close</button></form></dialog>
<dialog class="so-dlg" id="so-post"><form method="dialog">
<b id="so-pt"></b><p></p>Caption<textarea id="so-cap" rows="3"></textarea><p id="so-pm"></p>
<button type="button" class="yt-btn" id="so-go">Post</button> <button class="yt-btn">Close</button></form></dialog>
<script>
(()=>{
const $=id=>document.getElementById(id),H={'Content-Type':'application/json','X-NeroEdit':'1'};
let st={tiktok:{},instagram:{}},clip,plat;
const send=(u,b)=>fetch(u,{method:'POST',headers:H,body:JSON.stringify(b)}).then(r=>r.json().then(d=>({ok:r.ok,d})));
function refresh(){fetch('/social/status').then(r=>r.json()).then(s=>{st=s;
  if($('so-ttb'))$('so-ttb').textContent=s.tiktok.connected?'TikTok connected':'Connect TikTok';
  if($('so-igb'))$('so-igb').textContent=s.instagram.connected?'Instagram connected':'Connect Instagram'})}
const wait=setInterval(()=>{const m=$('yt-main');if(!m)return;clearInterval(wait);
  for(const [id,txt] of [['so-ttb','Connect TikTok'],['so-igb','Connect Instagram']]){
    const b=document.createElement('button');b.type='button';b.id=id;b.className='so';b.textContent=txt;m.before(b)}
  $('so-ttb').onclick=()=>st.tiktok.connected?alert('TikTok is connected'):st.tiktok.client?location.href='/tiktok/connect':$('so-tt').showModal();
  $('so-igb').onclick=()=>st.instagram.connected?alert('Instagram is connected'):$('so-ig').showModal();
  const a=document.createElement('button');a.type='button';a.id='so-acc';a.className='so';a.textContent='Accounts';m.before(a);
  a.onclick=async()=>{const y=await fetch('/youtube/status').then(r=>r.json()).catch(()=>({}));
    for(const [id,ok] of [['so-r-yt',y.connected],['so-r-tt',st.tiktok.connected],['so-r-ig',st.instagram.connected]]){
      $(id).textContent=ok?'Connected':'Connect';$(id).disabled=!!ok}
    $('so-acc-dlg').showModal()};
  for(const [id,target] of [['so-r-yt','yt-main'],['so-r-tt','so-ttb'],['so-r-ig','so-igb']])
    $(id).onclick=()=>{$('so-acc-dlg').close();$(target).click()};
  refresh()},300);
$('so-tt-save').onclick=async()=>{const r=await send('/social/tiktok/client',{client_key:$('so-ttk').value,client_secret:$('so-tts').value});
  r.ok?location.href='/tiktok/connect':alert(r.d.error)};
$('so-ig-save').onclick=async()=>{const r=await send('/social/instagram',{token:$('so-igt').value,user_id:$('so-igi').value});
  $('so-igm').textContent=r.ok?'Saved.':r.d.error;if(r.ok){refresh();setTimeout(()=>$('so-ig').close(),700)}};
$('so-go').onclick=async()=>{
  if(!st[plat].connected){$('so-pm').textContent='Connect it first (sidebar).';return}
  $('so-go').disabled=true;$('so-pm').textContent='Uploading...';
  try{const r=await send('/social/post',{...clip,platform:plat,caption:$('so-cap').value});$('so-pm').textContent=r.d.msg||r.d.error}
  catch(e){$('so-pm').textContent='Upload failed: '+e.message}
  $('so-go').disabled=false};
setInterval(()=>document.querySelectorAll('.yt-post:not(.so-post)').forEach(y=>{
  if(y.dataset.so)return;y.dataset.so=1;
  const v=y.closest('div')?.querySelector('video')||[...document.querySelectorAll('video')].find(x=>y.parentElement.contains(x));
  let prev=y;
  for(const [p,label] of [['tiktok','TikTok'],['instagram','Instagram']]){
    const b=document.createElement('button');b.type='button';b.className='yt-btn yt-post so-post';b.textContent=label;
    b.onclick=()=>{
      let card=y.parentElement;while(card&&card.querySelectorAll('video').length!==1)card=card.parentElement;
      const vid=card&&card.querySelector('video');if(!vid)return;
      const parts=new URL(vid.currentSrc||vid.src,location.href).pathname.split('/').map(decodeURIComponent);
      clip={jid:parts.at(-2),name:parts.at(-1)};plat=p;
      $('so-pt').textContent='Post to '+label;$('so-pm').textContent='';
      $('so-cap').value=clip.name.replace(/^[0-9]+_|[.]mp4$/g,'').replace(/_/g,' ');
      $('so-cap').parentElement.style.opacity=p==='tiktok'?.5:1;
      $('so-post').showModal()};
    prev.after(b);prev=b}
}),1500);
})();
</script>
"""

if __name__ == "__main__":
    app_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "podcast_app_directed.py")
    code = open(app_file, encoding="utf-8").read()
    anchor = "youtube_post.register(app)\n"
    assert anchor in code, "Install youtube_post.py first"
    if "social_post.register" not in code:
        code = code.replace(anchor, anchor + "import social_post\nsocial_post.register(app)\n", 1)
        open(app_file, "w", encoding="utf-8").write(code)
    print("installed")
