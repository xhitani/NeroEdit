"""Stream clips: gameplay on top, face camera below. Run once to install."""
import os
import re

import numpy as np

BASE = os.path.dirname(os.path.abspath(__file__))
GUIDE = ("This is a livestream. Pick the funniest, most intense or most surprising moments: "
         "big reactions, fails, clutch plays, rage, jokes and chat banter. Skip idle talk and waiting.")
_CAMS = {}


def adjust(o, payload):
    """Called with the parsed job options. Turns on the stream layout when asked for."""
    if payload.get("layout") == "stream":
        o.update(layout="stream", camera="follow", track_faces=False, frame="full")
        o["guidance"] = o.get("guidance") or GUIDE
    return o


def _find_cam(video):
    """Where the streamer's face camera sits: (frame_w, frame_h, face_x, face_y, face_w, face_h)."""
    import cv2
    import director
    cap = cv2.VideoCapture(video)
    W, H, n = int(cap.get(3)), int(cap.get(4)), cap.get(cv2.CAP_PROP_FRAME_COUNT)
    if W <= 0 or H <= 0 or n < 30:
        cap.release()
        return None
    detect, close, _ = director._make_detector(BASE)
    sw = 640
    sh = max(2, int(H * sw / W))
    boxes = []
    try:
        for i in range(16):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(n * (0.08 + 0.84 * i / 15)))
            ok, f = cap.read()
            if not ok:
                continue
            faces = detect(cv2.resize(f, (sw, sh)), (i + 1) * 1000)
            if faces:
                x, y, w, h = max(faces, key=lambda b: b[2] * b[3])
                boxes.append([v * W / sw for v in (x, y, w, h)])
    finally:
        cap.release()
        close()
    if len(boxes) < 4:
        return None
    med = np.median(boxes, axis=0)
    near = [b for b in boxes if abs(b[0] - med[0]) < med[2] * 0.6 and abs(b[1] - med[1]) < med[3] * 0.6]
    if len(near) < 0.6 * len(boxes):       # the face moves around: not a fixed face camera
        return None
    return (W, H, *[float(v) for v in np.median(near, axis=0)])


def filter(video, o):
    """Filtergraph for the stream layout, or None to fall back to the normal layout."""
    if video not in _CAMS:
        try:
            _CAMS[video] = _find_cam(video)
        except Exception as e:  # noqa: BLE001
            print(f"[stream] face camera search failed ({e})", flush=True)
            _CAMS[video] = None
    cam = _CAMS[video]
    if not cam:
        print("[stream] no face camera found; using the normal layout", flush=True)
        return None
    W, H, fx, fy, fw, fh = cam
    ev = lambda v: int(v) // 2 * 2
    gw = ev(min(W, H * 0.9))
    gx = ev((W - gw) * float(o.get("crop_x", 50)) / 100)
    cw = ev(min(W, max(fw * 2.8, fh * 2.4)))
    ch = ev(cw * 2 / 3)
    cx = ev(min(max(0, fx + fw / 2 - cw / 2), W - cw))
    cy = ev(min(max(0, fy + fh / 2 - ch / 2), H - ch))
    print(f"[stream] face camera at x={cx} y={cy} size {cw}x{ch}", flush=True)
    return (f"[0:v]split[g][c];[g]crop={gw}:{H}:{gx}:0,scale=1080:1200:flags=lanczos[top];"
            f"[c]crop={cw}:{ch}:{cx}:{cy},scale=1080:720:flags=lanczos[bot];"
            f"[top][bot]vstack=inputs=2,format=yuv420p")


PATCH = """<script>(()=>{const g=Storage.prototype.getItem,s=Storage.prototype.setItem;
Storage.prototype.getItem=function(k){return g.call(this,'stream:'+k)};
Storage.prototype.setItem=function(k,v){return s.call(this,'stream:'+k,v)};
const f=window.fetch;window.fetch=(u,o)=>{
if(String(u).endsWith('/api/jobs')&&o&&o.method==='POST'&&o.body){try{const b=JSON.parse(o.body);b.layout='stream';o={...o,body:JSON.stringify(b)}}catch(e){}}
return f(u,o)}})()</script>"""

NAV = """<script>(()=>{const w=setInterval(()=>{const f=document.querySelector('#yt-side a[href="/football"]');if(!f)return;clearInterval(w);
const a=document.createElement('a');a.href='/stream';a.textContent='Stream clips';if(location.pathname==='/stream')a.className='on';f.after(a)},300)})()</script>"""


def register(app):
    @app.get("/stream")
    def stream_page():
        fn = next(app.view_functions[r.endpoint] for r in app.url_map.iter_rules()
                  if r.rule == "/" and "GET" in r.methods)
        html = app.make_response(fn()).get_data(as_text=True)
        for a, b in (("Vertical Studio", "Stream Studio"),
                     ("Podcast &amp; interview vertical clipper", "Livestream highlight clipper"),
                     ("Podcast & interview vertical clipper", "Livestream highlight clipper")):
            html = html.replace(a, b)
        html, n = re.subn(r"<head[^>]*>", lambda m: m.group(0) + PATCH, html, count=1)
        return html if n else PATCH + html

    @app.after_request
    def stream_nav(resp):
        if resp.mimetype == "text/html" and resp.status_code == 200:
            resp.direct_passthrough = False
            resp.set_data(resp.get_data(as_text=True).replace("</body>", NAV + "</body>"))
        return resp


if __name__ == "__main__":
    p = os.path.join(BASE, "podcast_app_directed.py")
    code = open(p, encoding="utf-8").read()
    if "stream_mode" not in code:
        def swap(old, new):
            global code
            assert code.count(old) == 1, "not found, nothing changed: " + old
            code = code.replace(old, new)
        swap("def parse_options(payload):", "def _parse_options_base(payload):")
        swap("def render_clip(video, a, b, out, ass, o, track_expr=None):",
             "def parse_options(payload):\n    return stream_mode.adjust(_parse_options_base(payload), payload)\n\n\n"
             "def render_clip(video, a, b, out, ass, o, track_expr=None):")
        swap("    vf = frame_filter(o, track_expr)\n",
             '    vf = (stream_mode.filter(video, o) if o.get("layout") == "stream" else None) '
             "or frame_filter(o, track_expr)\n")
        swap("youtube_post.register(app)\n",
             "youtube_post.register(app)\nimport stream_mode\nstream_mode.register(app)\n")
        open(p, "w", encoding="utf-8").write(code)
    print("installed")
