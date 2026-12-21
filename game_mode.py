"""Game clips: many short vertical clips from gameplay, picked by sound and on-screen action."""
import os
import re
import subprocess

import numpy as np

BASE = os.path.dirname(os.path.abspath(__file__))
STEP = 0.5  # seconds per analysis window


def adjust(o, payload):
    if payload.get("layout") == "game":
        o.update(layout="game", camera="follow", track_faces=False, frame="blur", game_ai=bool(o.get("use_ai")),
                 use_ai=False)
        if (payload.get("count"), payload.get("min_len"), payload.get("max_len")) in {(5, 20, 60), (5, 20.0, 60.0), (None, None, None)}:
            o.update(count=12, min_len=15.0, max_len=45.0)   # page defaults become game defaults
    return o


def _z(v):
    med = np.median(v)
    mad = np.median(np.abs(v - med)) * 1.4826 + 1e-6
    return np.clip((v - med) / mad, -2, 6)


def _signals(video, check):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", video, "-vn", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
                         stdin=subprocess.DEVNULL, capture_output=True).stdout
    x = np.frombuffer(raw, np.float32)
    hop = int(8000 * STEP)
    n = len(x) // hop
    db = (20 * np.log10(np.sqrt((x[:n * hop].reshape(n, hop) ** 2).mean(axis=1)) + 1e-5)) if n else np.zeros(0)
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", video, "-an", "-vf", "fps=2,scale=64:36,format=gray",
                             "-f", "rawvideo", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    prev, mot = None, []
    while True:
        check()
        b = proc.stdout.read(64 * 36)
        if len(b) < 64 * 36:
            break
        f = np.frombuffer(b, np.uint8).astype(np.float32)
        mot.append(0.0 if prev is None else float(np.abs(f - prev).mean()))
        prev = f
    proc.wait()
    m = max(len(db), len(mot))
    pad = lambda a: np.pad(np.asarray(a, dtype=float), (0, m - len(a)))
    return pad(db), pad(mot)


def pick(video, o, check):
    """Candidate clips around the loudest, fastest moments, best first."""
    db, mot = _signals(video, check)
    m = len(db)
    dur = m * STEP
    L = (o["min_len"] + o["max_len"]) / 2
    if m < 4:
        raise RuntimeError("Could not read this video")
    if dur <= o["min_len"]:
        return [{"score": 1.0, "start": 0.0, "end": dur, "text": "", "title": "Full clip", "reason": ""}]
    k = min(121, m // 2 * 2 - 1) if m > 3 else 3
    padded = np.pad(db, k // 2, mode="edge")
    base = np.median(np.lib.stride_tricks.sliding_window_view(padded, k), axis=1)
    score = _z(db - base) + 0.6 * _z(mot)
    sm = np.convolve(score, np.ones(6) / 6, mode="same")
    picks = []
    want = o["count"] * 3 if o.get("game_ai") else o["count"]
    for i in np.argsort(-sm):
        t = i * STEP
        s = min(max(0.0, t - 0.4 * L), max(0.0, dur - L))
        e = min(dur, s + L)
        if any(s < p["end"] and e > p["start"] for p in picks):
            continue
        picks.append({"score": round(float(sm[i]), 2), "start": s, "end": e, "text": "",
                      "title": f"Moment at {int(t) // 60}:{int(t) % 60:02d}",
                      "reason": f"Loud and fast action (loudness {float(_z(db - base)[i]):+.1f}, motion {float(_z(mot)[i]):+.1f})"})
        if len(picks) >= want:
            break
    print(f"[game] picked {len(picks)} moments", flush=True)
    return picks


def rank(pool, segs, o, key, model, title):
    """Let Groq choose and name the best moments. Returns the pool re-ordered, or unchanged on any problem."""
    import json
    if not key or len(pool) < 2:
        return pool
    lines = []
    for i, c in enumerate(pool):
        said = " ".join(str(g.get("text") or "") for g in segs
                        if g.get("start") is not None and g["end"] > c["start"] and g["start"] < c["end"])
        lines.append(f"CANDIDATE {i}: {c['start']:.0f}-{c['end']:.0f}s | {c['reason']}\n"
                     f"Speech: {said[:300] or '(none)'}")
    prompt = f"""You edit a gaming Shorts/Reels channel. Video: {title or 'unknown'}
{('Guidance: ' + o['guidance']) if o.get('guidance') else ''}
Choose exactly {o['count']} candidates. They were found by loudness and fast on-screen action, so use the speech when there is some, and otherwise the signals. Prefer strong reactions, funny or intense speech, and a spread across the video. Do not change timestamps.
For each give a short, punchy English title (max 60 characters) that fits what happens and does not lie.
Return JSON only: {{"clips":[{{"candidate":3,"score":8,"title":"..."}}]}}

""" + "\n\n".join(lines)
    try:
        from groq import Groq
        raw = Groq(api_key=key, timeout=120).chat.completions.create(
            model=model, temperature=0.2, messages=[{"role": "user", "content": prompt}]).choices[0].message.content or ""
        data = json.loads(re.search(r"\{.*\}", raw, re.S).group(0))
        chosen, used = [], set()
        for it in data.get("clips", []):
            i = int(it.get("candidate"))
            if 0 <= i < len(pool) and i not in used:
                used.add(i)
                c = dict(pool[i])
                c["title"] = str(it.get("title") or c["title"]).strip()[:80]
                c["score"] = f"AI · {it.get('score', '')}"
                chosen.append(c)
        print(f"[game] AI chose {len(chosen)} moments", flush=True)
        return chosen + [c for i, c in enumerate(pool) if i not in used] if chosen else pool
    except Exception as e:  # noqa: BLE001
        print(f"[game] AI unavailable ({e}); using the loudest moments", flush=True)
        return pool


def filter(video, o):
    """Face camera split if the streamer has one, else the centre of the picture zoomed over a blur."""
    import stream_mode
    f = stream_mode.filter(video, o)
    if f:
        return f
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", video], capture_output=True, text=True).stdout
    W, H = (int(v) for v in out.strip().split(",")[:2])
    cw = int(min(W, H * 0.8)) // 2 * 2
    cx = int((W - cw) * float(o.get("crop_x", 50)) / 100) // 2 * 2
    return ("[0:v]split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            f"boxblur=30:5[bg];[b]crop={cw}:{H}:{cx}:0,scale=1080:1350:flags=lanczos[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p")


def register(app):
    import stream_mode

    patch = stream_mode.PATCH.replace("'stream:'", "'game:'").replace("b.layout='stream'", "b.layout='game'")
    nav = (stream_mode.NAV.replace('a[href="/football"]', 'a[href="/stream"]').replace("/stream'", "/game'")
           .replace("Stream clips", "Game clips").replace("location.pathname==='/stream'", "location.pathname==='/game'"))

    @app.get("/game")
    def game_page():
        fn = next(app.view_functions[r.endpoint] for r in app.url_map.iter_rules()
                  if r.rule == "/" and "GET" in r.methods)
        html = app.make_response(fn()).get_data(as_text=True)
        for a, b in (("Vertical Studio", "Game Studio"),
                     ("Podcast &amp; interview vertical clipper", "Gameplay highlight clipper"),
                     ("Podcast & interview vertical clipper", "Gameplay highlight clipper")):
            html = html.replace(a, b)
        html, n = re.subn(r"<head[^>]*>", lambda m: m.group(0) + patch, html, count=1)
        return html if n else patch + html

    @app.after_request
    def game_nav(resp):
        if resp.mimetype == "text/html" and resp.status_code == 200:
            resp.direct_passthrough = False
            resp.set_data(resp.get_data(as_text=True).replace("</body>", nav + "</body>"))
        return resp


if __name__ == "__main__":
    p = os.path.join(BASE, "podcast_app_directed.py")
    code = open(p, encoding="utf-8").read()
    if "game_mode" not in code:
        def swap(old, new):
            global code
            assert code.count(old) == 1, "not found, nothing changed: " + old
            code = code.replace(old, new)
        swap("return stream_mode.adjust(_parse_options_base(payload), payload)",
             "return game_mode.adjust(stream_mode.adjust(_parse_options_base(payload), payload), payload)")
        swap('o.get("layout") == "stream" else None)', 'o.get("layout") in ("stream", "game") else None)')
        swap('        if not segs:\n            raise RuntimeError("No speech or captions could be extracted")\n',
             '        if not segs and opts.get("layout") != "game":\n            raise RuntimeError("No speech or captions could be extracted")\n')
        swap('''        rule_picks, _ = pick_clips(
            segs, heat, opts["count"], opts["min_len"], opts["max_len"]
        )
        import signals
        signals.add_audio_signals(video, segs, rule_picks)
''', '''        if opts.get("layout") == "game":
            update_job(jid, step="Finding the loudest, fastest moments...", pct=60)
            rule_picks = game_mode.pick(video, opts, check_cancel)
        else:
            rule_picks, _ = pick_clips(
                segs, heat, opts["count"], opts["min_len"], opts["max_len"]
            )
            import signals
            signals.add_audio_signals(video, segs, rule_picks)
''')
        swap('            a, b = clip_word_bounds(p, segs, opts["lead"], opts["tail"])\n',
             '            a, b = ((p["start"], p["end"]) if opts.get("layout") == "game"\n                    else clip_word_bounds(p, segs, opts["lead"], opts["tail"]))\n')
        swap("stream_mode.register(app)\n", "stream_mode.register(app)\nimport game_mode\ngame_mode.register(app)\n")
        open(p, "w", encoding="utf-8").write(code)
    code = open(p, encoding="utf-8").read()
    old = "            rule_picks = game_mode.pick(video, opts, check_cancel)\n"
    if "game_mode.rank" not in code and old in code:
        code = code.replace(old, old + '            if opts.get("game_ai"):\n'
            '                update_job(jid, step="Asking the AI to choose and name the best moments...", pct=62)\n'
            "                rule_picks = game_mode.rank(rule_picks, segs, opts, groq_api_key(), GROQ_MODEL, title)\n")
        open(p, "w", encoding="utf-8").write(code)
    old = 'vf = (stream_mode.filter(video, o) if o.get("layout") in ("stream", "game") else None) '
    if "game_mode.filter" not in code and old in code:
        code = code.replace(old, 'vf = (game_mode.filter(video, o) if o.get("layout") == "game" else '
                                 'stream_mode.filter(video, o) if o.get("layout") == "stream" else None) ')
        open(p, "w", encoding="utf-8").write(code)
    print("installed")
