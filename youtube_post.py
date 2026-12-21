"""Connect YouTube and post clips from the NeroEdit interface. Run once to install."""
import glob, json, os, secrets, time, urllib.error, urllib.parse, urllib.request

DATA = os.environ.get("CLIPPER_DATA", "/data")
CLIENT = os.path.join(DATA, "youtube_client.json")
TOKEN = os.path.join(DATA, "youtube_token.json")
REDIRECT = "http://localhost:5000/youtube/callback"
SCOPE = "https://www.googleapis.com/auth/youtube.upload"
STATES = set()


def save(path, obj):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(obj, f)


def client():
    with open(CLIENT) as f:
        d = json.load(f)
    return d.get("web") or d["installed"]


def token_request(extra):
    c = client()
    data = dict(extra, client_id=c["client_id"], client_secret=c["client_secret"])
    with urllib.request.urlopen("https://oauth2.googleapis.com/token",
                                urllib.parse.urlencode(data).encode(), timeout=30) as r:
        return json.load(r)


def access_token():
    with open(TOKEN) as f:
        t = json.load(f)
    if t["expires"] < time.time() + 60:
        new = token_request({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
        t.update(access_token=new["access_token"], expires=time.time() + new["expires_in"])
        save(TOKEN, t)
    return t["access_token"]


def upload(path, title, privacy, kids):
    with open(path, "rb") as f:
        video = f.read()
    meta = {"snippet": {"title": title[:100], "categoryId": "22"},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": kids}}
    auth = {"Authorization": "Bearer " + access_token()}
    start = urllib.request.Request(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        json.dumps(meta).encode(),
        dict(auth, **{"Content-Type": "application/json", "X-Upload-Content-Type": "video/mp4"}))
    with urllib.request.urlopen(start, timeout=60) as r:
        url = r.headers["Location"]
    put = urllib.request.Request(url, video, dict(auth, **{"Content-Type": "video/mp4"}), method="PUT")
    with urllib.request.urlopen(put, timeout=900) as r:
        return json.load(r)["id"]


def register(app):
    from flask import jsonify, redirect, request

    def ours():  # blocks other websites from posting through your browser
        return request.headers.get("X-NeroEdit") == "1"

    @app.get("/youtube/status")
    def yt_status():
        return jsonify(client=os.path.isfile(CLIENT), connected=os.path.isfile(TOKEN))

    @app.post("/youtube/client")
    def yt_client():
        d = request.get_json(silent=True) or {}
        if not ours() or not (d.get("web") or d.get("installed")):
            return jsonify(error="That is not a Google client file"), 400
        save(CLIENT, d)
        return jsonify(ok=True)

    @app.get("/youtube/connect")
    def yt_connect():
        state = secrets.token_urlsafe(16)
        STATES.add(state)
        q = {"client_id": client()["client_id"], "redirect_uri": REDIRECT, "response_type": "code",
             "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state}
        return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(q))

    @app.get("/youtube/callback")
    def yt_callback():
        if request.args.get("state") not in STATES or not request.args.get("code"):
            return "Sign-in was cancelled or expired. Go back and try again.", 400
        STATES.discard(request.args["state"])
        t = token_request({"grant_type": "authorization_code", "code": request.args["code"],
                           "redirect_uri": REDIRECT})
        t["expires"] = time.time() + t["expires_in"]
        save(TOKEN, t)
        return redirect("/")

    @app.post("/youtube/upload")
    def yt_upload():
        d = request.get_json(silent=True) or {}
        jid, name = (os.path.basename(str(d.get(k, ""))) for k in ("jid", "name"))
        found = glob.glob(os.path.join(DATA, "output", "**", glob.escape(jid), glob.escape(name)),
                          recursive=True)
        if not ours() or not name.endswith(".mp4") or not found:
            return jsonify(error="Clip not found"), 400
        privacy = d.get("privacy") if d.get("privacy") in ("private", "unlisted", "public") else "private"
        try:
            vid = upload(found[0], str(d.get("title") or name), privacy, bool(d.get("kids")))
        except urllib.error.HTTPError as e:
            return jsonify(error=e.read().decode(errors="replace")[:400]), 502
        except Exception as e:  # noqa: BLE001
            return jsonify(error=str(e)), 502
        return jsonify(url="https://youtu.be/" + vid)

    @app.after_request
    def yt_inject(resp):
        if resp.mimetype == "text/html" and resp.status_code == 200:
            resp.direct_passthrough = False
            resp.set_data(resp.get_data(as_text=True).replace(
                "</body>", (FOOTBALL if request.path.startswith("/football") else "") + UI + "</body>"))
        return resp


FOOTBALL = ""


UI = """
<style>
.yt-btn{padding:8px 14px;border-radius:10px;border:1px solid #d19a52;background:#0b0b0f;color:#d19a52;font:600 13px system-ui;cursor:pointer}
body{padding-left:220px}
#yt-side{position:fixed;inset:0 auto 0 0;width:220px;box-sizing:border-box;padding:18px 12px;display:flex;flex-direction:column;gap:4px;background:#08080b;border-right:1px solid #24242d;z-index:99999;font:500 14px system-ui}
#yt-side b{color:#dcdbe1;padding:0 10px 14px;font-size:15px}
#yt-side a,#yt-main{padding:10px;border:0;border-radius:8px;background:none;color:#b5b4bf;text-align:left;text-decoration:none;font:inherit;cursor:pointer}
#yt-side a:hover,#yt-side a.on,#yt-main:hover{background:#14141a;color:#e4e3e8}
#yt-main{margin-top:auto;border-top:1px solid #24242d}
#football-link{display:none!important}
@media(max-width:800px){body{padding:0 0 60px}#yt-side{inset:auto 0 0 0;width:auto;flex-direction:row;padding:8px}#yt-side b{display:none}#yt-main{margin:0 0 0 auto;border:0}}
.yt-post{display:inline-block;margin:8px 0 0 14px;padding:4px 10px;font-size:12px}
#yt-dlg{background:#0b0b0f;color:#dcdbe1;border:1px solid #24242d;border-radius:14px;padding:20px;width:min(340px,90vw);font:14px system-ui}
#yt-dlg input[type=text],#yt-dlg select{width:100%;margin:6px 0 12px;padding:8px;background:#14141a;color:#dcdbe1;border:1px solid #24242d;border-radius:8px}
</style>
<nav id="yt-side"><b>NeroEdit</b><a href="/">Podcast clips</a><a href="/football">Football goals</a><button type="button" id="yt-main">Connect YouTube</button></nav>
<dialog id="yt-help" style="background:#0b0b0f;color:#dcdbe1;border:1px solid #24242d;border-radius:14px;padding:20px;max-width:360px;font:14px system-ui"><form method="dialog">
<p>One-time setup: YouTube needs a key file (.json) from your own Google account.</p>
<p><a href="https://console.cloud.google.com" target="_blank" style="color:#d19a52">Open Google Cloud</a>, enable YouTube Data API v3, then create an OAuth web client with this redirect address:</p>
<p><code>http://localhost:5000/youtube/callback</code></p><p>Download its JSON file, then choose it here.</p>
<button type="button" class="yt-btn" id="yt-pick">Choose file</button> <button class="yt-btn">Close</button></form></dialog>
<input id="yt-file" type="file" accept=".json" hidden>
<dialog id="yt-dlg"><form method="dialog">
Title<input type="text" id="yt-title" maxlength="100">
Visibility<select id="yt-priv"><option value="private">Private</option><option value="unlisted">Unlisted</option><option value="public">Public</option></select>
<label><input type="checkbox" id="yt-kids"> Made for kids</label><p id="yt-msg"></p>
<button type="button" class="yt-btn" id="yt-go">Post</button> <button class="yt-btn">Close</button>
</form></dialog>
<script>
(()=>{
const $=id=>document.getElementById(id), H={'Content-Type':'application/json','X-NeroEdit':'1'};
let st={}, clip;
fetch('/youtube/status').then(r=>r.json()).then(s=>{st=s;if(s.connected)$('yt-main').textContent='YouTube connected'});
$('yt-main').onclick=()=>st.client?location.href='/youtube/connect':$('yt-help').showModal();
$('yt-pick').onclick=()=>$('yt-file').click();
document.querySelector('#yt-side a[href="'+location.pathname+'"]')?.classList.add('on');
$('yt-file').onchange=async e=>{
  const r=await fetch('/youtube/client',{method:'POST',headers:H,body:await e.target.files[0].text()});
  r.ok?location.href='/youtube/connect':alert('That is not a Google client file');
};
$('yt-go').onclick=async()=>{
  if(!st.connected){$('yt-msg').textContent='Connect YouTube first.';return}
  $('yt-go').disabled=true;$('yt-msg').textContent='Uploading...';
  try{
    const r=await fetch('/youtube/upload',{method:'POST',headers:H,body:JSON.stringify({...clip,title:$('yt-title').value,privacy:$('yt-priv').value,kids:$('yt-kids').checked})});
    const d=await r.json();$('yt-msg').textContent=d.url?'Posted: '+d.url:d.error;
  }catch(e){$('yt-msg').textContent='Upload failed: '+e.message}
  $('yt-go').disabled=false;
};
setInterval(()=>document.querySelectorAll('video').forEach(v=>{
  const src=v.currentSrc||v.src||v.querySelector('source')?.src||'';
  if(v.dataset.yt||!src.includes('.mp4'))return;
  v.dataset.yt=1;
  const b=document.createElement('button');b.type='button';b.className='yt-btn yt-post';b.textContent='Post to YouTube';
  b.onclick=()=>{
    const p=new URL(v.currentSrc||src,location.href).pathname.split('/').map(decodeURIComponent);
    clip={jid:p.at(-2),name:p.at(-1)};
    $('yt-title').value=clip.name.replace(/^\\d+_|\\.mp4$/g,'').replace(/_/g,' ');
    $('yt-msg').textContent='';$('yt-dlg').showModal();
  };
  let a=null;
  for(let n=v.parentElement;n&&n!==document.body&&!a&&n.querySelectorAll('video').length===1;n=n.parentElement)
    a=[...n.querySelectorAll('a')].find(x=>x.hasAttribute('download')||/download/i.test(x.textContent));
  if(a)a.insertAdjacentElement('afterend',b);
}),1500);
})();
</script>
"""


if __name__ == "__main__":
    app_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "podcast_app_directed.py")
    code = open(app_file, encoding="utf-8").read()
    if "youtube_post.register" not in code:
        mark = 'if __name__ == "__main__":' if 'if __name__ == "__main__":' in code else "if __name__ == '__main__':"
        assert mark in code, "start line not found, nothing changed"
        i = code.rindex(mark)
        open(app_file, "w", encoding="utf-8").write(
            code[:i] + "import youtube_post\nyoutube_post.register(app)\n\n\n" + code[i:])
    print("installed")
