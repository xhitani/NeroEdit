"""The scoreboard finds the goals. Groq only trims each clip: where it starts and ends."""
import json
import os

import numpy as np

MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
TRIM = ("These are timestamped football commentary lines (seconds) around one goal scored near second "
        "{t:.0f}. Do not judge whether it is a goal. Only trim the clip: start where the attack leading "
        "to the goal begins, end when the celebration calls finish, before replays or other talk. "
        "Reply with JSON {{\"start\": seconds, \"end\": seconds}}.")


def _key():
    key = (os.environ.get("GROQ_API_KEY") or "").strip()
    for path in ("/run/secrets/groq_key", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".groq_key")):
        if not key and os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
    return key


def _trim(t, lines, notes):
    """(start, end) from Groq, or None. Kept within safe limits around the goal."""
    key = _key()
    near = [(s, words) for s, words in lines if t - 35 <= s <= t + 25]
    if not key or not near:
        return None
    try:
        from groq import Groq
        text = "\n".join(f"[{s:.0f}] {words}" for s, words in near)
        reply = Groq(api_key=key, timeout=90, max_retries=5).chat.completions.create(
            model=MODEL, temperature=0, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": TRIM.format(t=t)}, {"role": "user", "content": text}])
        data = json.loads(reply.choices[0].message.content)
        start, end = float(data["start"]), float(data["end"])
    except Exception as e:  # noqa: BLE001
        notes.append(f"Groq trim failed: {str(e)[:120]}")
        return None
    start = max(0.0, min(max(start, t - 30), t - 6))     # always some build-up
    end = max(min(end, t + 20), t + 5)                    # always the ball going in and a reaction
    return start, end


def pick(video, segs, found, rms, win, ctx, count, keywords):
    """Return (goals, notes). `found` is used only when no scoreboard can be read."""
    import scoreboard
    notes = []
    seen = []                                      # did a reader actually find the scoreboard?

    def listen(*args, **kwargs):
        if "first seen" in " ".join(str(x) for x in args):
            seen.append(True)
        print(*args, **kwargs)

    scoreboard.print = listen
    try:
        changes = scoreboard.score_changes(video) or scoreboard.pl_score_changes(video)
    finally:
        del scoreboard.print
    lines = [(float(s["start"]), s["text"].strip()) for s in segs or []
             if s.get("start") is not None and (s.get("text") or "").strip()]
    loud = np.convolve(rms, np.ones(6) / 6, mode="same") if len(rms) >= 6 else np.asarray(rms)

    goals = []
    for lo, since in changes:
        i, j = int(lo / win), min(len(loud), int(since / win) + 1)
        t = (i + int(np.argmax(loud[i:j]))) * win if j > i else max(0.0, since - 10)
        goals.append({"t": float(t), "kw": "scoreboard", "roar": 0.0, "score": 10.0,
                      "source": "scoreboard", "direct": True})
    if not changes and seen:
        notes.append("Scoreboard read and the score never changed: no goals in this video.")
    elif not changes:
        notes.append("No readable scoreboard: using commentary and crowd (may include misses).")
        goals = [dict(g) for g in found]
    goals = sorted(goals, key=lambda g: g["t"])[:count]

    if not lines:
        notes.append("No transcript: choose 'Commentary + crowd' so Groq can trim.")
    elif not _key():
        notes.append("No Groq key: using your build-up and celebration times.")
    for g in goals:
        ctx.check_cancel()
        cut = _trim(g["t"], lines, notes)
        if cut:
            g["start"], g["end"] = cut
        how = f"trimmed by Groq {cut[0]:.0f}s-{cut[1]:.0f}s" if cut else "default length"
        notes.append(f"GOAL at {g['t']:.0f}s from {g['source']}, {how}")
    for line in notes:
        print("[goals]", line, flush=True)
    return goals, notes
