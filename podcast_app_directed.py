import faulthandler, signal
faulthandler.register(signal.SIGUSR1)
#!/usr/bin/env python3
"""Podcast / interview -> vertical short clips.

Pipeline:
yt-dlp -> Whisper/video captions -> Groq/rule clip selection
-> word-aware cuts -> Talker face tracking
-> FFmpeg vertical rendering -> saved Library.

Run inside your whisper-venv:
    python podcast_app.py

Only use videos you own or have permission to reuse.
"""

import glob
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid

import numpy as np
from flask import Flask, Response, abort, jsonify, request, send_from_directory

try:
    import director  # cuts to whoever is talking; see director.py
except Exception as _director_error:  # missing file or OpenCV: the old tracker still works
    director = None
    print(f"[director] not available: {_director_error}", flush=True)


class JobCancelled(BaseException):
    """Raised inside a job thread when the user pressed Stop (BaseException so that
    ordinary `except Exception` fallbacks never swallow it)."""


_CANCEL = {}              # job id -> True once Stop was pressed
_RUNNING = set()          # ids of jobs that have a live worker thread
_tl = threading.local()   # the worker thread's own job id


def cancelled():
    return bool(_CANCEL.get(getattr(_tl, "jid", None)))


def check_cancel():
    if cancelled():
        raise JobCancelled()


if director is not None:
    director.should_stop = cancelled

try:
    import football  # goal finder + action-following camera; see football.py
except Exception as _football_error:  # missing file or OpenCV: the podcast clipper still works
    football = None
    print(f"[football] not available: {_football_error}", flush=True)

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("CLIPPER_DATA") or BASE     # Docker: a mounted volume such as /data
IN_DIR = os.path.join(DATA_DIR, "input")
OUT_DIR = os.path.join(DATA_DIR, "output", "podcast")
FRONTEND_FILE = os.path.join(BASE, "vertical_studio_podcast_clipper_frontend.html")

os.makedirs(IN_DIR, exist_ok=True)
os.makedirs(OUT_DIR, exist_ok=True)

HOST = os.environ.get("PODCAST_HOST", "0.0.0.0")
PORT = int(os.environ.get("PODCAST_PORT", "5001"))
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
LLM_MAX_CHARS = 300000
VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov")

HOOK = {
    "never", "secret", "truth", "biggest", "worst", "best",
    "crazy", "actually", "honestly", "wait", "really", "amazing"
}
BAD_START = {"and", "but", "so", "because", "then", "which", "that", "or"}

JID_RE = re.compile(r"^[0-9a-f]{8}$")
CLIP_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\.mp4$", re.I)

app = Flask(__name__)
JOBS = {}
JOBS_LOCK = threading.Lock()
_models = {}
_model_lock = threading.Lock()


# ---------------------------------------------------------------- helpers

def _clock(sec):
    """72.0 -> '1:12', 5400 -> '1:30:00'"""
    m, s = divmod(int(max(0, sec)), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def is_public_url(url):
    """False for addresses on this machine or a private network (the server would otherwise
    fetch them for anyone who can reach this page). Set ALLOW_PRIVATE_URLS=1 to switch it off."""
    if os.environ.get("ALLOW_PRIVATE_URLS") == "1":
        return True
    import ipaddress
    import socket
    from urllib.parse import urlparse
    try:
        host = urlparse(url).hostname
        if not host:
            return False
        infos = socket.getaddrinfo(host, None)
    except (OSError, ValueError):
        return False                      # cannot be resolved, so the downloader would fail anyway
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return False
    return True


def run(cmd, on_line=None):
    """Run a command and return a CompletedProcess.

    Output is read while the command runs, so `on_line` can report progress (yt-dlp prints
    percentages), and the command is killed as soon as the job is stopped."""
    import collections
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace", bufsize=1)
    out_lines = collections.deque(maxlen=400)
    err_lines = collections.deque(maxlen=400)

    def pump(stream, sink):
        for line in stream:
            sink.append(line)
            if on_line is not None:
                try:
                    on_line(line)
                except Exception:  # noqa: BLE001 - progress reporting must never break the command
                    pass

    pumps = [threading.Thread(target=pump, args=(proc.stdout, out_lines), daemon=True),
             threading.Thread(target=pump, args=(proc.stderr, err_lines), daemon=True)]
    for t in pumps:
        t.start()
    try:
        while proc.poll() is None:
            if cancelled():
                proc.kill()
                raise JobCancelled()
            time.sleep(0.2)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for t in pumps:
            t.join(timeout=2)
        for stream in (proc.stdout, proc.stderr):          # do not leak the pipes
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
    p = subprocess.CompletedProcess(cmd, proc.returncode, "".join(out_lines), "".join(err_lines))
    if p.returncode != 0:
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-4:]
        raise RuntimeError(
            f"{os.path.basename(cmd[0])} failed: " + " | ".join(tail)
        )
    return p


def get_model(size):
    with _model_lock:
        if size not in _models:
            from faster_whisper import WhisperModel
            _models[size] = WhisperModel(
                size, device="cpu", compute_type="int8"
            )
        return _models[size]


def fnum(v, default=0.0):
    try:
        x = float(v)
        return x if np.isfinite(x) else float(default)
    except (TypeError, ValueError):
        return float(default)


def num(v, lo, hi, default):
    try:
        x = float(v)
        if not np.isfinite(x):
            return float(default)
    except (TypeError, ValueError):
        return float(default)
    return max(float(lo), min(float(hi), x))


def choice(v, allowed, default):
    return v if v in allowed else default


def source_files(jid):
    return glob.glob(os.path.join(IN_DIR, f"job_{jid}.*"))


def remove_sources(jid):
    freed = 0
    for p in source_files(jid):
        try:
            freed += os.path.getsize(p)
            os.remove(p)
        except OSError:
            pass
    return freed


def folder_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def safe_filename(title, number):
    """Create a safe filename from an AI-generated title."""
    title = (title or "").lower().strip()
    title = re.sub(r"[^a-z0-9]+", "_", title)
    title = title.strip("_")[:65].strip("_")

    if not title:
        title = "highlight"

    return f"{number:02d}_{title}.mp4"


def unique_filename(title, number, used_names):
    """Prevent duplicate filenames within one job."""
    filename = safe_filename(title, number)
    stem, ext = os.path.splitext(filename)
    candidate = filename
    suffix = 2

    while candidate.lower() in used_names:
        candidate = f"{stem}_{suffix}{ext}"
        suffix += 1

    used_names.add(candidate.lower())
    return candidate


def update_job(jid, **fields):
    with JOBS_LOCK:
        job = JOBS.get(jid)
        if not job:
            return
        job.update(fields)
        snapshot = dict(job)
    job_dir = os.path.join(OUT_DIR, jid)
    if os.path.isdir(job_dir):
        save_meta(job_dir, snapshot)


def get_job(jid):
    if not JID_RE.match(jid or ""):
        return None
    with JOBS_LOCK:
        if jid in JOBS:
            return dict(JOBS[jid])
    meta_path = os.path.join(OUT_DIR, jid, "meta.json")
    if os.path.isfile(meta_path):
        with open(meta_path, encoding="utf-8") as f:
            data = json.load(f)
        with JOBS_LOCK:
            JOBS[jid] = dict(data)
        return data
    return None


# ---------------------------------------------------------------- transcript & spelling

def name_replacements(title, guidance=""):
    """Build safe proper-name fixes derived from the video title and guidance."""
    context = f"{title or ''} {guidance or ''}"
    replacements = []

    if re.search(r"\bhaaland\b", context, re.I):
        replacements.append((re.compile(r"\bErling\s+Holland\b", re.I), "Erling Haaland"))
        replacements.append((re.compile(r"\bHolland\b"), "Haaland"))

    return replacements


def apply_name_fixes(text, replacements):
    out = text or ""
    for pattern, fixed in replacements:
        out = pattern.sub(fixed, out)
    return out


def normalize_segments_names(segs, title, guidance=""):
    replacements = name_replacements(title, guidance)
    if not replacements:
        return segs

    for s in segs:
        if s.get("text"):
            s["text"] = apply_name_fixes(s["text"], replacements)
        for w in s.get("words", []):
            if w.get("w"):
                w["w"] = apply_name_fixes(w["w"], replacements)
    return segs


def _download_once(url, jid, want_subs):
    tmpl = os.path.join(IN_DIR, f"job_{jid}.%(ext)s")

    last_pct = [-1]

    def on_progress(line):
        m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
        if m and int(float(m.group(1))) != last_pct[0]:
            last_pct[0] = int(float(m.group(1)))
            update_job(jid, step=f"Downloading the video... {last_pct[0]}%")

    # H.264 first: VP9/AV1 often cannot be decoded by OpenCV, which the camera tracking needs
    run([
        sys.executable, "-m", "yt_dlp", "--no-playlist", "--newline",
        "-f", ("bv*[height<=720][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=720][vcodec^=avc1]+ba"
               "/bv*[height<=720]+ba/b[height<=720]"),
        "--merge-output-format", "mp4",
        "--write-info-json", "-o", tmpl, url
    ], on_line=on_progress)

    if want_subs:
        try:
            run([
                sys.executable, "-m", "yt_dlp", "--no-playlist",
                "--skip-download", "--write-subs",
                "--sub-langs", "en.*,en", "--sub-format", "vtt",
                "--convert-subs", "vtt", "-o", tmpl, url
            ])
        except RuntimeError:
            pass

    video = next(
        (p for p in source_files(jid) if p.lower().endswith(VIDEO_EXT)),
        None
    )

    if not video:
        raise RuntimeError("Download finished but no video file was found")

    vtt = next(
        iter(sorted(glob.glob(os.path.join(IN_DIR, f"job_{jid}.*.vtt")))),
        None
    )

    title, heat = "", None
    info_path = os.path.join(IN_DIR, f"job_{jid}.info.json")

    if os.path.isfile(info_path):
        with open(info_path, encoding="utf-8") as f:
            info = json.load(f)
        title = info.get("title") or ""
        heat = info.get("heatmap")

    return video, title, heat, vtt


def download(url, jid, want_subs):
    for attempt in range(1, 4):
        try:
            return _download_once(url, jid, want_subs)
        except RuntimeError as e:
            if attempt == 3 or not re.search(r"HTTP Error (403|503)", str(e)):
                raise
            print(f"[download] attempt {attempt} refused, retrying", flush=True)
            update_job(jid, step=f"YouTube refused, retrying ({attempt + 1} of 3)...")
            time.sleep(20 * attempt)


def build_sentences(words):
    sents, cur = [], []

    for k, w in enumerate(words):
        if w.get("s") is None or w.get("e") is None:
            continue
        ws = fnum(w.get("s"), 0.0)
        we = fnum(w.get("e"), ws)
        cur.append({"w": str(w.get("w") or ""), "s": ws, "e": we})

        nxt = None
        if k + 1 < len(words) and words[k + 1].get("s") is not None:
            nxt = fnum(words[k + 1].get("s"), we)

        end_punct = cur[-1]["w"].rstrip()[-1:] in ".?!"
        long_gap = nxt is not None and (nxt - cur[-1]["e"]) > 1.0

        if end_punct or long_gap or len(cur) >= 40 or nxt is None:
            sents.append({
                "start": cur[0]["s"],
                "end": cur[-1]["e"],
                "text": "".join(x["w"] for x in cur).strip(),
                "words": cur
            })
            cur = []

    return sents


def build_whisper_prompt(title, guidance=""):
    parts = []
    if title:
        parts.append(title.strip())
    if guidance:
        parts.append(guidance.strip())
    prompt = " ".join(parts).strip()
    return prompt[:500] if prompt else None


def transcribe(video, title, size, guidance="", translate=False):
    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", video,
            "-vn", "-ac", "1", "-ar", "16000",
            "-f", "f32le", "-"
        ],
        capture_output=True, check=True
    ).stdout

    audio = np.frombuffer(raw, dtype=np.float32)
    total = len(audio) / 16000.0
    report_jid = getattr(_tl, "jid", None)
    last_report = 0.0

    segs, _ = get_model(size).transcribe(
        audio,
        word_timestamps=True,
        vad_filter=True,
        initial_prompt=build_whisper_prompt(title, guidance),
        task="translate" if translate else "transcribe"
    )

    words = []

    for s in segs:
        check_cancel()
        if report_jid and time.time() - last_report > 2.0:
            last_report = time.time()
            update_job(report_jid, step=f"Transcribing... {_clock(s.end)} of {_clock(total)}")
        for w in (s.words or []):
            if w.start is not None and w.end is not None:
                words.append({
                    "w": w.word,
                    "s": fnum(w.start, 0.0),
                    "e": fnum(w.end, 0.0)
                })

    return build_sentences(words) if words else []


def vtt_seconds(t):
    secs = 0.0

    for part in t.replace(",", ".").split(":"):
        secs = secs * 60.0 + fnum(part, 0.0)

    return secs


def parse_vtt(path):
    with open(path, encoding="utf-8", errors="ignore") as f:
        text = f.read().replace("\r", "")

    cues, prev = [], ""

    for block in re.split(r"\n\n+", text):
        lines = block.strip().split("\n")
        k = next(
            (n for n, ln in enumerate(lines) if "-->" in ln),
            None
        )

        if k is None:
            continue

        try:
            a, b = [
                x.strip().split(" ")[0]
                for x in lines[k].split("-->")[:2]
            ]
            st, en = vtt_seconds(a), vtt_seconds(b)
        except (ValueError, IndexError):
            continue

        txt = " ".join(lines[k + 1:])
        txt = html.unescape(re.sub(r"<[^>]+>", "", txt))
        txt = re.sub(r"\[[^\]]*\]", " ", txt)
        txt = txt.replace("\u266a", " ").replace(">>", " ")
        txt = " ".join(txt.split())

        if txt and txt != prev:
            cues.append((st, en, txt))

        prev = txt

    return cues


def words_from_cues(cues):
    words = []

    for st, en, txt in cues:
        st_f = fnum(st, 0.0)
        en_f = max(st_f, fnum(en, st_f))
        toks = txt.split()

        if not toks:
            continue

        total = float(sum(len(t) + 1 for t in toks))
        if total <= 0.0:
            continue

        t0 = st_f
        span = en_f - st_f

        for t in toks:
            d = span * ((len(t) + 1) / total)

            words.append({
                "w": " " + t,
                "s": t0,
                "e": t0 + d
            })

            t0 += d

    return words


# ---------------------------------------------------------------- choosing clips

def heat_bonus(heat, a, b):
    if not isinstance(heat, list) or not heat:
        return 0.0

    vals = []
    for h in heat:
        if not isinstance(h, dict):
            continue
        if h.get("start_time") is None or h.get("end_time") is None or h.get("value") is None:
            continue
        hs = fnum(h.get("start_time"), 0.0)
        he = fnum(h.get("end_time"), 0.0)
        hv = fnum(h.get("value"), 0.0)
        if he > a and hs < b:
            vals.append(hv)

    return 3.0 * (sum(vals) / len(vals)) if vals else 0.0


def _text_quality_score(text, duration, before_gap=0.0, after_gap=0.0, heat=0.0):
    """Local editor score used only to create a strong candidate pool."""
    low = text.lower()
    tokens = re.findall(r"[\w']+", low, flags=re.UNICODE)
    if not tokens or duration <= 0:
        return -999.0

    score = 0.0
    first = tokens[0] if tokens else ""
    last = tokens[-1] if tokens else ""

    if first in BAD_START:
        score -= 2.5
    if last in BAD_START:
        score -= 1.5
    if "?" in text:
        score += 1.5
    if re.search(r"\b(why|how|what|when|who|where|really|actually|never|ever)\b", low):
        score += 1.5
    score += min(3.0, sum(1 for w in HOOK if re.search(rf"\b{re.escape(w)}\b", low)))
    score += min(2.0, len(re.findall(r"[!?]", text)) * 0.45)
    score += 1.0 if re.search(r"\b\d+(?:\.\d+)?\b", text) else 0.0
    score += 0.8 if re.search(r"\b(because|but|however|until|then|so)\b", low) else 0.0
    score += min(1.5, len(tokens) / max(duration, 1.0) / 2.6)
    if after_gap >= 0.35:
        score += 0.7
    if before_gap >= 0.35:
        score += 0.5
    score += heat
    return score


def _candidate_text(segs, i, j):
    return " ".join(str(x.get("text") or "").strip() for x in segs[i:j + 1]).strip()


def pick_clips(segs, heat, count, min_len, max_len):
    """Build a diverse pool of complete-speech candidates.

    The old selector ranked every possible long window and often rewarded duration
    and punctuation rather than a real hook/payoff.  This version first finds
    natural speech boundaries, then scores a much smaller set of editorially sane
    candidates.  Groq can subsequently choose from this pool.
    """
    valid = [s for s in segs if s.get("start") is not None and s.get("end") is not None and s.get("text")]
    if not valid:
        return [], 0

    candidates = []
    n = len(valid)
    for i in range(n):
        a = fnum(valid[i]["start"])
        before = 99.0 if i == 0 else max(0.0, a - fnum(valid[i - 1]["end"], a))
        # Avoid starting deep inside another sentence unless the transcript has a
        # genuine pause. This removes the common "because/and/so" bad openings.
        if before < 0.18 and str(valid[i].get("text") or "").split()[:1] and \
                str(valid[i].get("text") or "").split()[0].lower().strip(".,?!") in BAD_START:
            continue

        for j in range(i, n):
            b = fnum(valid[j]["end"], a)
            dur = b - a
            if dur > max_len:
                break
            if dur < min_len:
                continue

            after = 99.0 if j == n - 1 else max(0.0, fnum(valid[j + 1]["start"], b) - b)
            text = _candidate_text(valid, i, j)
            if len(text.split()) < 20:
                continue
            # Prefer an actual sentence/pausal ending. Never force an unfinished line
            # simply because it happens to hit max_len.
            end_punct = str(valid[j].get("text") or "").rstrip().endswith((".", "!", "?"))
            if not end_punct and after < 0.55:
                continue

            sc = _text_quality_score(text, dur, before, after, heat_bonus(heat, a, b))
            # Slight preference for 25-50s, but never enough to beat a strong hook.
            ideal = min(max_len - 2.0, max(min_len + 4.0, (min_len + max_len) / 2.0))
            sc -= abs(dur - ideal) / 25.0
            candidates.append({
                "score": round(sc, 2), "i": i, "j": j,
                "start": a, "end": b, "text": text,
            })

    candidates.sort(key=lambda x: x["score"], reverse=True)

    # Non-maximum suppression: retain candidates from different transcript regions.
    pool = []
    separation = max(3.0, min_len * 0.20)
    for q in candidates:
        if any(not (q["end"] + separation <= p["start"] or q["start"] - separation >= p["end"]) for p in pool):
            continue
        pool.append(q)
        if len(pool) >= max(30, count * 10):
            break

    return pool, len(candidates)


def groq_api_key():
    """GROQ_API_KEY, else a Docker secret (/run/secrets/groq_key), else the .groq_key file."""
    key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if key:
        return key
    for path in ("/run/secrets/groq_key", os.path.join(BASE, ".groq_key")):
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
            if key:
                return key
    return ""


def llm_pick(segs, rule_picks, count, min_len, max_len, title, guidance):
    """Ask Groq to rank pre-built candidates instead of inventing timestamps."""
    api_key = groq_api_key()
    if not api_key or not rule_picks:
        return None

    from groq import Groq

    candidates = rule_picks[:max(30, count * 10)]
    lines = []
    for idx, c in enumerate(candidates):
        lines.append(
            f"CANDIDATE {idx}: {c['start']:.2f}-{c['end']:.2f} "
            f"({c['end']-c['start']:.1f}s){c.get('audio_note', '')}\n{c['text']}"
        )
    candidate_text = "\n\n".join(lines)
    prompt = f"""You are the final editor for a TikTok/Reels/Shorts podcast clipper.
Choose exactly {count} candidates from the list below. Allowed length: {min_len:.0f}-{max_len:.0f}s.
Video: {title or 'unknown'}
{('User guidance: ' + guidance) if guidance else ''}

Choose candidates using these rules, in this order:
1. The opening must create curiosity immediately. Reject greetings, generic setup and weak context.
2. A stranger should understand the topic from the clip itself.
3. There must be a satisfying payoff: answer, reveal, punchline, strong opinion, surprising fact, emotional beat or memorable story.
4. Prefer clips with a clear beginning -> development -> payoff. Do not choose a clip only because it contains a question.
5. Prefer specific names, numbers, conflict, humor, surprise and quotable lines.
6. Do not choose overlapping or near-duplicate moments. Spread selections across the source.
7. Do not invent facts and do not change the candidate timestamps.
8. AUDIO shows measured reactions and energy. Use it to decide between similarly strong candidates.

Return JSON ONLY:
{{"clips":[{{"candidate":3,"score":9,"title":"short title","hook":"why the opening works","payoff":"what lands","reason":"brief editorial reason"}}]}}
Score 1-10. Be strict: if a candidate is weak, do not select it.

{candidate_text}"""

    client = Groq(api_key=api_key, timeout=120)
    resp = client.chat.completions.create(
        model=GROQ_MODEL,
        temperature=0.10,
        messages=[{"role": "user", "content": prompt}]
    )
    raw = resp.choices[0].message.content or ""
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None

    picked = []
    used = set()
    for item in data.get("clips", []):
        try:
            idx = int(item.get("candidate"))
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx >= len(candidates) or idx in used:
            continue
        q = dict(candidates[idx])
        if any(not (q["end"] <= r["start"] or q["start"] >= r["end"]) for r in picked):
            continue
        used.add(idx)
        attn = fnum(item.get("score"), q.get("score", 0.0))
        q["score"] = f"AI · {attn:g}"
        q["attn"] = attn
        q["title"] = str(item.get("title") or "").strip()[:80]
        q["reason"] = (
            f"Hook: {str(item.get('hook') or '')[:120]} | "
            f"Payoff: {str(item.get('payoff') or '')[:120]} | "
            f"{str(item.get('reason') or '')[:180]}"
        )[:500]
        picked.append(q)
        if len(picked) >= count:
            break

    # If AI is selective, fill only with high-quality non-overlapping local candidates.
    if len(picked) < count:
        for q in candidates:
            if len(picked) >= count:
                break
            if all(q["end"] <= r["start"] or q["start"] >= r["end"] for r in picked):
                picked.append(q)
    return picked[:count] or None


# ---------------------------------------------------------------- word-aware cuts

def clip_word_bounds(p, segs, lead, tail):
    """Use actual word timestamps as the clip's speech boundaries."""
    words = [
        w
        for s in segs[p["i"]:p["j"] + 1]
        for w in s.get("words", [])
        if w.get("s") is not None
        and w.get("e") is not None
        and fnum(w.get("e")) > fnum(w.get("s"))
    ]

    if words:
        start = fnum(words[0].get("s"), fnum(p["start"]))
        end = fnum(words[-1].get("e"), fnum(p["end"]))
    else:
        start = fnum(p["start"], 0.0)
        end = fnum(p["end"], start + 1.0)

    return (
        max(0.0, start - fnum(lead, 0.25)),
        max(start + 0.1, end + fnum(tail, 0.25))
    )


def words_in_range(segs, a, b):
    out = []
    for s in segs:
        for w in s.get("words", []):
            if w.get("s") is None or w.get("e") is None:
                continue
            ws = fnum(w.get("s"), 0.0)
            we = fnum(w.get("e"), 0.0)
            if we >= a and ws <= b:
                out.append({"w": str(w.get("w") or ""), "s": ws, "e": we})
    return out


# ---------------------------------------------------------------- talker face tracker

def _mouth_motion_score(gray, prev_gray, ox, bw, bh, img_w, img_h):
    """Measure lower-face/lip/jaw motion between frames to favor the active talker."""
    if prev_gray is None or gray is None:
        return 0.0
    if gray.shape != prev_gray.shape:
        return 0.0

    # Lower half of face box covers lips, mouth, and jaw movement.
    x0 = max(0, min(img_w - 1, int(ox + bw * 0.15)))
    x1 = max(x0 + 1, min(img_w, int(ox + bw * 0.85)))
    y0 = max(0, min(img_h - 1, int(ox * 0 + (fnum(0) if False else 0))))
    _ = y0
    # Compute mouth box from normalized face coordinates passed as (y_top, h_box).
    return 0.0


def _compute_mouth_activity(gray, prev_gray, ox, oy, bw, bh, img_w, img_h):
    """Return normalized [0..1] lip/jaw motion inside the lower half of a face box."""
    if prev_gray is None or gray is None or gray.shape != prev_gray.shape:
        return 0.0

    x0 = max(0, min(img_w - 2, int(ox + bw * 0.18)))
    x1 = max(x0 + 2, min(img_w, int(ox + bw * 0.82)))
    y0 = max(0, min(img_h - 2, int(oy + bh * 0.55)))
    y1 = max(y0 + 2, min(img_h, int(oy + bh * 0.98)))

    if x1 <= x0 or y1 <= y0:
        return 0.0

    cur_roi = gray[y0:y1, x0:x1].astype(np.float32)
    prv_roi = prev_gray[y0:y1, x0:x1].astype(np.float32)
    diff = np.abs(cur_roi - prv_roi)
    mean_diff = float(np.mean(diff))

    # ~1.5-10 gray levels of per-pixel change corresponds to speech/lip articulation.
    return max(0.0, min(1.0, (mean_diff - 1.2) / 7.5))


def _track_iou(a, b):
    if not a or not b:
        return 0.0
    ax1, ay1, ax2, ay2 = a; bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2-ix1), max(0.0, iy2-iy1)
    inter = iw*ih
    aa = max(1.0, (ax2-ax1)*(ay2-ay1)); bb = max(1.0, (bx2-bx1)*(by2-by1))
    return inter / max(1.0, aa+bb-inter)


def _compress_crop_path(samples, max_points=16):
    """Keep key moments and remove tiny camera jitters."""
    if not samples:
        return []
    clean=[]
    for t,x in samples:
        if not clean or abs(x-clean[-1][1]) >= 3.0:
            clean.append((float(t),float(x)))
        else:
            clean[-1]=(float(t),float((clean[-1][1]+x)/2.0))
    if len(clean) <= max_points:
        return clean
    # Uniform time buckets preserve shot changes much better than taking every Nth sample.
    out=[]
    step=(clean[-1][0]-clean[0][0])/max(1,max_points-1)
    for k in range(max_points):
        target=clean[0][0]+k*step
        nearest=min(clean,key=lambda q:abs(q[0]-target))
        out.append(nearest)
    out[0]=clean[0]; out[-1]=clean[-1]
    ded=[]
    for q in out:
        if not ded or q[0]>ded[-1][0]: ded.append(q)
    return ded


def face_tracking_expression(video, clip_start, clip_end, manual_x=50):
    """Multi-face active-speaker tracker.

    It tracks identities across frames, scores recent mouth motion over time, detects
    hard cuts, and outputs a short smooth crop path. It never builds the old giant
    hundreds-of-branches FFmpeg expression.
    """
    import cv2
    cap=cv2.VideoCapture(video)
    if not cap.isOpened(): return None
    width=int(fnum(cap.get(cv2.CAP_PROP_FRAME_WIDTH),0)); height=int(fnum(cap.get(cv2.CAP_PROP_FRAME_HEIGHT),0))
    if width<=0 or height<=0:
        cap.release(); return None

    # If the source is already 9:16, there is no horizontal crop to perform.
    scale=max(1080.0/width,1920.0/height)
    scaled_w=width*scale
    max_x=max(0.0,scaled_w-1080.0)
    if max_x < 2.0:
        cap.release(); return "0"

    model_path=os.path.join(BASE,"models","face_detector.tflite")
    if not os.path.isfile(model_path):
        cap.release(); print(f"[tracking] missing {model_path}",flush=True); return None
    try:
        import mediapipe as mp
        opts=mp.tasks.vision.FaceDetectorOptions(
            base_options=mp.tasks.BaseOptions(model_asset_path=model_path),
            running_mode=mp.tasks.vision.RunningMode.VIDEO,
            min_detection_confidence=0.58,
            min_suppression_threshold=0.35,
        )
        detector=mp.tasks.vision.FaceDetector.create_from_options(opts)
    except Exception as e:
        cap.release(); print(f"[tracking] detector init failed: {e}",flush=True); return None

    duration=max(0.1,fnum(clip_end)-fnum(clip_start))
    step=0.16
    tracks={}; next_id=0; active_id=None; samples=[]; prev_gray=None; prev_hist=None

    def detect(frame, gray, t_ms):
        nonlocal prev_gray
        small_w=640; small_h=max(1,int(height*small_w/width))
        small=cv2.resize(frame,(small_w,small_h),interpolation=cv2.INTER_AREA)
        rgb=cv2.cvtColor(small,cv2.COLOR_BGR2RGB)
        res=detector.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB,data=rgb),t_ms)
        out=[]
        for d in res.detections or []:
            if not d.categories or d.bounding_box is None: continue
            conf=fnum(d.categories[0].score,0)
            if conf < 0.58: continue
            bb=d.bounding_box; x=float(bb.origin_x); y=float(bb.origin_y); bw=float(bb.width); bh=float(bb.height)
            x=max(0,x); y=max(0,y); bw=min(bw,small_w-x); bh=min(bh,small_h-y)
            if bw<24 or bh<24: continue
            box=(x,y,x+bw,y+bh); cx=x+bw/2; area=bw*bh/(small_w*small_h)
            talk=_compute_mouth_activity(gray,prev_gray,x,y,bw,bh,small_w,small_h)
            out.append({"box":box,"cx":cx,"conf":conf,"area":area,"talk":talk,"sw":small_w})
        return out,small

    try:
        t=0.0
        while t<=duration+1e-3:
            check_cancel()
            cap.set(cv2.CAP_PROP_POS_MSEC,(fnum(clip_start)+t)*1000.0)
            ok,frame=cap.read()
            if not ok: t+=step; continue
            small_w=640; small_h=max(1,int(height*small_w/width))
            small=cv2.resize(frame,(small_w,small_h),interpolation=cv2.INTER_AREA)
            gray=cv2.cvtColor(small,cv2.COLOR_BGR2GRAY)
            hist=cv2.calcHist([gray],[0],None,[32],[0,256]); cv2.normalize(hist,hist)
            cut=prev_hist is not None and float(cv2.compareHist(prev_hist,hist,cv2.HISTCMP_BHATTACHARYYA))>0.43
            if cut:
                # Do not delete tracks; just force the next detection to re-establish the active shot.
                active_id=None
                for tr in tracks.values(): tr["stale"]=True

            try:
                rgb=cv2.cvtColor(small,cv2.COLOR_BGR2RGB)
                res=detector.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB,data=rgb),int(round(t*1000)))
                dets=[]
                for d in res.detections or []:
                    if not d.categories or d.bounding_box is None: continue
                    conf=fnum(d.categories[0].score,0)
                    if conf<0.58: continue
                    bb=d.bounding_box; x=max(0.0,float(bb.origin_x)); y=max(0.0,float(bb.origin_y)); bw=min(float(bb.width),small_w-x); bh=min(float(bb.height),small_h-y)
                    if bw<24 or bh<24: continue
                    box=(x,y,x+bw,y+bh); cx=x+bw/2; area=bw*bh/(small_w*small_h)
                    talk=_compute_mouth_activity(gray,prev_gray,x,y,bw,bh,small_w,small_h)
                    dets.append({"box":box,"cx":cx,"conf":conf,"area":area,"talk":talk})
            except Exception as e:
                print(f"[tracking] detection error: {e}",flush=True); dets=[]

            # Match detections to existing identities using IoU + center distance.
            used=set(); assignments=[]
            for tid,tr in tracks.items():
                best=None; best_cost=999.0
                for di,d in enumerate(dets):
                    if di in used: continue
                    iou=_track_iou(tr["box"],d["box"])
                    dist=abs(tr["cx"]-d["cx"])/small_w
                    cost=(1.0-iou)*0.72+min(1.0,dist)*0.28
                    if iou>=0.05 and cost<best_cost:
                        best_cost=cost; best=(di,d)
                if best is not None and best_cost<0.62:
                    di,d=best; used.add(di); assignments.append((tid,d))

            for tid,d in assignments:
                tr=tracks[tid]
                tr["box"]=d["box"]; tr["cx"]=d["cx"]
                tr["conf"]=0.75*tr["conf"]+0.25*d["conf"]
                tr["area"]=0.75*tr["area"]+0.25*d["area"]
                tr["talk"]=0.55*tr["talk"]+0.45*d["talk"]
                tr["recent_talk"]=0.25*tr["recent_talk"]+0.75*d["talk"]
                tr["last"]=t; tr["stale"]=False

            for di,d in enumerate(dets):
                if di in used: continue
                tid=next_id; next_id+=1
                tracks[tid]={"box":d["box"],"cx":d["cx"],"conf":d["conf"],"area":d["area"],"talk":d["talk"],"recent_talk":d["talk"],"last":t,"stale":False}

            for tid in list(tracks):
                if t-tracks[tid]["last"]>1.0:
                    del tracks[tid]

            chosen=None
            if tracks:
                scored=[]
                for tid,tr in tracks.items():
                    # Recent mouth motion is deliberately dominant; size/confidence only break ties.
                    score=2.8*tr["recent_talk"]+1.4*tr["talk"]+0.65*tr["conf"]+0.45*min(1.0,tr["area"]*10.0)
                    if tid==active_id: score+=0.35
                    if tr["stale"]: score-=0.4
                    scored.append((score,tid,tr))
                scored.sort(reverse=True,key=lambda q:q[0])
                best_score,best_id,best=scored[0]
                if active_id in tracks:
                    cur=tracks[active_id]
                    cur_score=2.8*cur["recent_talk"]+1.4*cur["talk"]+0.65*cur["conf"]+0.45*min(1.0,cur["area"]*10.0)+0.35
                    # Require a meaningful advantage before switching speakers.
                    chosen=active_id if cur_score >= best_score-0.45 else best_id
                else:
                    chosen=best_id
                active_id=chosen

            if chosen is not None:
                tr=tracks[chosen]
                face_center_source=(tr["cx"]/small_w)*width
                # Crop center at 46% of output width; leaves slightly more room in front of a speaker.
                desired=max(0.0,min(max_x,face_center_source*scale-1080*0.46))
                if not samples:
                    x=desired
                else:
                    old=samples[-1][1]
                    alpha=0.72 if cut else 0.30
                    # Limit camera speed to avoid ugly jumps.
                    delta=max(-180.0,min(180.0,(desired-old)*alpha))
                    x=max(0.0,min(max_x,old+delta))
                samples.append((t,x))
            elif samples:
                samples.append((t,samples[-1][1]))

            prev_gray=gray; prev_hist=hist; t+=step
    finally:
        cap.release(); detector.close()

    if not samples: return None
    path=_compress_crop_path(samples,16)
    if path and path[0][0]>0: path.insert(0,(0.0,path[0][1]))
    if path and path[-1][0]<duration: path.append((duration,path[-1][1]))
    # Keep expression intentionally tiny: <= 16 key points.
    expr=f"{path[-1][1]:.1f}"
    for k in range(len(path)-2,-1,-1):
        t0,x0=path[k]; t1,x1=path[k+1]
        if t1-t0<0.02: continue
        if abs(x1-x0)<2:
            branch=f"{x0:.1f}"
        else:
            branch=f"({x0:.1f}+({x1-x0:.1f})*(t-{t0:.2f})/{t1-t0:.2f})"
        expr=f"if(lt(t\\,{t1:.2f})\\,{branch}\\,{expr})"
    print(f"[tracking] {len(samples)} raw samples -> {len(path)} stable crop points",flush=True)
    return expr


# ---------------------------------------------------------------- rendering

def ass_header(size, align, margin_v):
    return (
        "[Script Info]\nScriptType: v4.00+\n"
        "PlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,DejaVu Sans,{size},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,5,0,"
        f"{align},60,60,{margin_v},0\n"
        f"Style: Karaoke,DejaVu Sans,{size},&H0000FFFF,&H00FFFFFF,"
        f"&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,5,0,"
        f"{align},60,60,{margin_v},0\n"
        "Style: Title,DejaVu Sans,64,&H00FFFFFF,&H00FFFFFF,"
        "&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,0,"
        "8,70,70,170,0\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\n"
    )


def ass_time(t):
    t_f = max(0.0, fnum(t, 0.0))
    return f"{int(t_f // 3600)}:{int(t_f % 3600 // 60):02d}:{t_f % 60:05.2f}"


def ass_clean(t):
    return (
        t.replace("{", "(")
        .replace("}", ")")
        .replace("\n", " ")
    )


def write_ass(path, words, offset, o, title, dur):
    size = {
        "small": 52,
        "medium": 64,
        "large": 80
    }[o["cap_size"]]

    if o["cap_pos"] == "middle":
        align, mv = 5, 0
    elif o["cap_pos"] == "top":
        align, mv = 8, 380
    else:
        align, mv = 2, (
            320 if o["frame"] == "full" else 560
        )

    lines = [ass_header(size, align, mv)]

    if o["title_overlay"] and title:
        lines.append(
            f"Dialogue: 1,{ass_time(0)},"
            f"{ass_time(min(3.0, fnum(dur, 3.0)))},"
            f"Title,,0,0,0,,{ass_clean(title)}\n"
        )

    if o["captions"]:
        n = o["cap_words"]

        for k in range(0, len(words), n):
            chunk = words[k:k + n]

            if not chunk:
                continue

            if o["karaoke"]:
                parts = []

                for q, w in enumerate(chunk):
                    ws = fnum(w.get("s"), 0.0)
                    we = fnum(w.get("e"), ws)
                    nxt = (
                        fnum(chunk[q + 1].get("s"), we)
                        if q + 1 < len(chunk)
                        else we
                    )

                    cs = max(
                        1,
                        int(round((nxt - ws) * 100.0))
                    )

                    parts.append(
                        "{\\k%d}%s" % (
                            cs,
                            ass_clean(str(w.get("w") or "").strip())
                        )
                    )

                text = " ".join(parts)
                style = "Karaoke"

            else:
                text = " ".join(
                    ass_clean(str(w.get("w") or "").strip())
                    for w in chunk
                )
                style = "Default"

            s0 = fnum(chunk[0].get("s"), 0.0) - fnum(offset, 0.0)
            e1 = fnum(chunk[-1].get("e"), s0) - fnum(offset, 0.0)

            lines.append(
                f"Dialogue: 0,"
                f"{ass_time(s0)},"
                f"{ass_time(e1)},"
                f"{style},,0,0,0,,{text}\n"
            )

    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(lines))


def frame_filter(o, track_expr=None):
    if o["frame"] == "full":
        if track_expr:
            crop_x = f"max(0\\,min(iw-ow\\,{track_expr}))"
        else:
            crop_x = f"(iw-ow)*{fnum(o['crop_x'], 50.0) / 100.0:.3f}"

        return (
            "[0:v]scale=1080:1920:"
            "force_original_aspect_ratio=increase,"
            f"crop=1080:1920:x='{crop_x}':y='(ih-oh)/2',"
            "format=yuv420p"
        )

    if o["frame"] == "bars":
        return (
            "[0:v]scale=1080:1920:"
            "force_original_aspect_ratio=decrease,"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
            "format=yuv420p"
        )

    return (
        "[0:v]split[a][b];"
        "[a]scale=1080:1920:"
        "force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=30:5[bg];"
        "[b]scale=1080:-2[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,"
        "format=yuv420p"
    )


def parse_options(payload):
    return game_mode.adjust(stream_mode.adjust(_parse_options_base(payload), payload), payload)


def render_clip(video, a, b, out, ass, o, track_expr=None):
    vf = (game_mode.filter(video, o) if o.get("layout") == "game" else stream_mode.filter(video, o) if o.get("layout") == "stream" else None) or frame_filter(o, track_expr)

    if ass:
        esc = (
            ass.replace("\\", "\\\\")
            .replace(":", "\\:")
            .replace("'", "\\'")
        )
        vf += f",subtitles='{esc}'"

    vf += "[v]"
    dur = max(0.1, fnum(b, 0.0) - fnum(a, 0.0))

    af = []

    if o["normalize"]:
        af.append("loudnorm=I=-16:TP=-1.5:LRA=11")

    if o["fade"]:
        af.append("afade=t=in:st=0:d=0.15")
        af.append(
            f"afade=t=out:st={max(0.0, dur - 0.25):.2f}:d=0.25"
        )

    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{fnum(a, 0.0):.3f}",
        "-t", f"{dur:.3f}",
        "-i", video,
        "-filter_complex", vf,
        "-map", "[v]"
    ]

    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=index",
            "-of", "csv=p=0", video
        ],
        capture_output=True,
        text=True
    )

    has_audio = bool(probe.stdout.strip())

    if has_audio:
        cmd += ["-map", "0:a:0"]

        if af:
            cmd += ["-af", ",".join(af)]
    else:
        cmd += ["-an"]

    cmd += [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-c:a", "aac",
        "-b:a", "160k",
        "-movflags", "+faststart",
        out
    ]

    run(cmd)


def save_meta(outdir, meta):
    path = os.path.join(outdir, "meta.json")
    tmp = path + ".tmp"

    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)

    os.replace(tmp, path)


# ---------------------------------------------------------------- pipeline worker

def _parse_options_base(payload):
    count = int(num(payload.get("count"), 1, 20, 5))
    min_len = num(payload.get("min_len"), 5, 180, 20.0)
    max_len = num(payload.get("max_len"), min_len, 300, max(min_len, 60.0))

    return {
        "url": str(payload.get("url") or "").strip(),
        "count": count,
        "min_len": min_len,
        "max_len": max_len,
        "caption_src": "whisper",  # always Whisper, translated to English
        "whisper": choice(payload.get("whisper"), {"tiny", "base", "small", "medium"}, "small"),
        "use_ai": bool(payload.get("use_ai", True)),
        "guidance": str(payload.get("guidance") or "").strip()[:300],
        "frame": choice(payload.get("frame"), {"full", "blur", "bars"}, "full"),
        "crop_x": num(payload.get("crop_x"), 0, 100, 50.0),
        "lead": num(payload.get("lead"), 0, 5, 0.25),
        "tail": num(payload.get("tail"), 0, 5, 0.25),
        "track_faces": bool(payload.get("track_faces", True)),
        "camera": choice(payload.get("camera"), {"director", "follow"}, "director"),
        "cap_size": choice(payload.get("cap_size"), {"small", "medium", "large"}, "medium"),
        "cap_pos": choice(payload.get("cap_pos"), {"bottom", "middle", "top"}, "bottom"),
        "cap_words": int(num(payload.get("cap_words"), 1, 15, 4)),
        "captions": bool(payload.get("captions", True)),
        "karaoke": bool(payload.get("karaoke", False)),
        "title_overlay": bool(payload.get("title_overlay", False)),
        "normalize": bool(payload.get("normalize", True)),
        "fade": bool(payload.get("fade", True)),
        "delete_source": bool(payload.get("delete_source", True)),
    }


def run_job(jid, opts):
    job_dir = os.path.join(OUT_DIR, jid)
    os.makedirs(job_dir, exist_ok=True)
    _tl.jid = jid
    _RUNNING.add(jid)

    try:
        update_job(jid, status="running", step="Downloading video...", pct=8)
        video, title, heat, vtt = download(
            opts["url"],
            jid,
            want_subs=(opts["caption_src"] == "video")
        )
        check_cancel()
        has_heat = bool(heat)
        update_job(
            jid,
            title=title or opts["url"],
            heatmap=has_heat,
            step="Preparing transcript...",
            pct=25
        )

        segs = []
        if opts["caption_src"] == "video" and vtt:
            cues = parse_vtt(vtt)
            words = words_from_cues(cues)
            segs = build_sentences(words)

        if not segs:
            update_job(
                jid,
                step=f"Transcribing with Whisper ({opts['whisper']})...",
                pct=40
            )
            segs = transcribe(video, title, opts["whisper"], opts["guidance"], translate=True)

        if not segs and opts.get("layout") != "game":
            raise RuntimeError("No speech or captions could be extracted")

        check_cancel()
        segs = normalize_segments_names(segs, title, opts["guidance"])

        update_job(jid, step="Selecting high-retention clips...", pct=60)
        if opts.get("layout") == "game":
            update_job(jid, step="Finding the loudest, fastest moments...", pct=60)
            rule_picks = game_mode.pick(video, opts, check_cancel)
            if opts.get("game_ai"):
                update_job(jid, step="Asking the AI to choose and name the best moments...", pct=62)
                rule_picks = game_mode.rank(rule_picks, segs, opts, groq_api_key(), GROQ_MODEL, title)
        else:
            rule_picks, _ = pick_clips(
                segs, heat, opts["count"], opts["min_len"], opts["max_len"]
            )
            import signals
            signals.add_audio_signals(video, segs, rule_picks)
        # rule_picks is a POOL of candidates for the AI to choose from, not the answer
        selected = rule_picks[:opts["count"]]

        if opts["use_ai"]:
            ai_picks, ai_note = None, ""
            small_pool = rule_picks[:max(10, opts["count"] * 3)]
            for attempt, pool in enumerate((rule_picks, small_pool)):
                check_cancel()
                try:
                    ai_picks = llm_pick(
                        segs,
                        pool,
                        opts["count"],
                        opts["min_len"],
                        opts["max_len"],
                        title,
                        opts["guidance"]
                    )
                    break
                except Exception as e:
                    ai_note = str(e)[:140]
                    print(f"[ai] attempt {attempt + 1} failed: {e}", flush=True)
            if ai_picks:
                selected = ai_picks
            elif ai_note:
                update_job(
                    jid,
                    step=f"AI unavailable ({ai_note}); using the top {len(selected)} rule-based clips",
                    pct=62
                )

        if not selected:
            raise RuntimeError("No candidate clips matched length/transcript rules")

        used_names = set()
        rendered_clips = []
        total = len(selected)

        for idx, p in enumerate(selected, start=1):
            check_cancel()
            base_pct = 65 + int(((idx - 1) / max(1, total)) * 30)
            clip_title = p.get("title") or f"Clip {idx}"
            update_job(
                jid,
                step=f"Rendering clip {idx}/{total}: {clip_title}...",
                pct=base_pct
            )

            a, b = ((p["start"], p["end"]) if opts.get("layout") == "game"
                    else clip_word_bounds(p, segs, opts["lead"], opts["tail"]))
            filename = unique_filename(clip_title, idx, used_names)
            out_path = os.path.join(job_dir, filename)
            ass_path = os.path.join(job_dir, f"{idx:02d}_subtitles.ass")

            clip_words = words_in_range(segs, a, b)

            camera_plan = None
            if (director is not None and opts["track_faces"] and opts["frame"] == "full"
                    and opts.get("camera", "director") == "director"):
                try:
                    update_job(
                        jid,
                        step=f"Directing the camera for clip {idx}/{total}...",
                        pct=base_pct
                    )
                    camera_plan = director.plan(video, a, b, clip_words, BASE)
                except Exception as e:
                    print(f"[director] {e}; using the old face tracker", flush=True)
                    check_cancel()

            track_expr = None
            if camera_plan is None and opts["track_faces"] and opts["frame"] == "full":
                track_expr = face_tracking_expression(
                    video, a, b, manual_x=opts["crop_x"]
                )
            write_ass(
                ass_path,
                clip_words,
                offset=a,
                o=opts,
                title=clip_title if opts["title_overlay"] else "",
                dur=(b - a)
            )

            ass_arg = ass_path if (opts["captions"] or opts["title_overlay"]) else None
            if camera_plan is not None:
                try:
                    director.render(video, a, b, out_path, ass_arg, opts, camera_plan)
                except Exception as e:
                    print(f"[director] {e}; rendering with the old method", flush=True)
                    check_cancel()
                    camera_plan = None
                    track_expr = face_tracking_expression(
                        video, a, b, manual_x=opts["crop_x"]
                    )
            if camera_plan is None:
                render_clip(video, a, b, out_path, ass_arg, opts, track_expr=track_expr)

            try:
                os.remove(ass_path)
            except OSError:
                pass

            rendered_clips.append({
                "file": filename,
                "url": f"/files/{jid}/{filename}",
                "start": round(a, 2),
                "end": round(b, 2),
                "score": p.get("score", ""),
                "title": clip_title,
                "reason": p.get("reason", ""),
                "text": p.get("text", ""),
            })

            update_job(jid, clips=list(rendered_clips))

        if opts["delete_source"]:
            remove_sources(jid)

        update_job(
            jid,
            status="done",
            step=f"Done: {len(rendered_clips)} vertical clips rendered",
            pct=100,
            clips=rendered_clips
        )
        for src in source_files(jid):  # free space: remove the download
            os.remove(src)

    except JobCancelled:
        if opts["delete_source"]:
            remove_sources(jid)
        kept_clips = (get_job(jid) or {}).get("clips") or []
        keep = {c.get("file") for c in kept_clips}
        for name in os.listdir(job_dir):          # drop the half-written clip, if any
            if name.endswith((".mp4", ".ass")) and name not in keep:
                try:
                    os.remove(os.path.join(job_dir, name))
                except OSError:
                    pass
        # status stays "error" so the existing page stops polling and re-enables Start
        update_job(
            jid,
            status="error",
            cancelled=True,
            step=f"Stopped by you ({len(kept_clips)} finished clip(s) kept)",
            pct=100
        )
    except Exception as e:
        if opts["delete_source"]:
            remove_sources(jid)
        update_job(
            jid,
            status="error",
            step=str(e),
            pct=100
        )
    finally:
        _RUNNING.discard(jid)
        _CANCEL.pop(jid, None)


# ---------------------------------------------------------------- routes

STOP_BUTTON_HTML = r"""
<a id="football-link" href="/football" style="position:fixed;right:20px;bottom:20px;z-index:99999;padding:9px 16px;border-radius:999px;border:1px solid #d19a52;background:#0b0b0f;color:#d19a52;font:600 14px system-ui,sans-serif;text-decoration:none">&#9917; Football goals</a>
<script id="stop-job-script">
(() => {
  let jobId = null;
  const btn = document.createElement('button');
  btn.id = 'stop-job-button';
  btn.textContent = '\u25A0 Stop job';
  btn.style.cssText = 'position:fixed;right:20px;bottom:20px;z-index:99999;padding:12px 20px;border-radius:10px;border:1px solid #e5484d;background:#1d1012;color:#ff7b7b;font:600 15px system-ui,sans-serif;cursor:pointer;box-shadow:0 4px 18px rgba(0,0,0,.5);display:none';
  document.body.appendChild(btn);
  const origFetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const resp = await origFetch(input, init);
    try {
      const url = typeof input === 'string' ? input : ((input && input.url) || '');
      const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
      if (method === 'POST' && /\/api\/jobs\/?(\?.*)?$/.test(url)) {
        resp.clone().json().then(d => { if (d && d.id) jobId = d.id; }).catch(() => {});
      }
    } catch (e) {}
    return resp;
  };
  async function tick() {
    const m = (document.body.innerText || '').match(/Active Job:\s*([0-9a-f]{8})/i);
    if (m) jobId = m[1].toLowerCase();
    if (!jobId) { btn.style.display = 'none'; return; }
    try {
      const r = await origFetch('/api/jobs/' + jobId);
      const j = r.ok ? await r.json() : null;
      const running = !!j && (j.status === 'queued' || j.status === 'running');
      btn.style.display = running ? 'block' : 'none';
      if (!running) { btn.disabled = false; btn.textContent = '\u25A0 Stop job'; }
    } catch (e) {}
  }
  btn.onclick = async () => {
    if (!jobId || !confirm('Stop this job? Clips that are already finished are kept.')) return;
    btn.disabled = true;
    btn.textContent = 'Stopping...';
    try { await origFetch('/api/jobs/' + jobId + '/cancel', {method: 'POST'}); } catch (e) {}
  };
  setInterval(tick, 1500);
  tick();
})();
</script>
"""


@app.route("/")
def index():
    if os.path.isfile(FRONTEND_FILE):
        with open(FRONTEND_FILE, encoding="utf-8") as f:
            page = f.read()
        if 'id="stop-job-script"' not in page:
            page = (page.replace("</body>", STOP_BUTTON_HTML + "</body>", 1)
                    if "</body>" in page else page + STOP_BUTTON_HTML)
        return Response(page, mimetype="text/html; charset=utf-8")
    return jsonify({"error": "Frontend HTML file not found"}), 404


@app.route("/api/jobs", methods=["POST"])
def create_job():
    payload = request.get_json(silent=True) or {}
    opts = parse_options(payload)

    if not opts["url"] or not re.match(r"^https?://", opts["url"], re.I):
        return jsonify({"error": "A valid http(s) video URL is required"}), 400
    if not is_public_url(opts["url"]):
        return jsonify({"error": "That address is not a public website (private-network addresses are blocked)"}), 400

    jid = uuid.uuid4().hex[:8]
    job_record = {
        "id": jid,
        "status": "queued",
        "step": "Queued...",
        "pct": 0,
        "title": opts["url"],
        "heatmap": False,
        "clips": [],
        "layout": (opts.get("layout") or payload.get("layout")) if (opts.get("layout") or payload.get("layout")) in ("stream", "game") else "podcast",
    }

    with JOBS_LOCK:
        JOBS[jid] = dict(job_record)

    os.makedirs(os.path.join(OUT_DIR, jid), exist_ok=True)
    save_meta(os.path.join(OUT_DIR, jid), job_record)

    t = threading.Thread(target=run_job, args=(jid, opts), daemon=True)
    t.start()

    return jsonify({"id": jid, "status": "queued"}), 202


import recents_ui
recents_ui.register(app, dict(OUT_DIR=OUT_DIR, IN_DIR=IN_DIR, RUNNING=_RUNNING, JOBS=JOBS, JOBS_LOCK=JOBS_LOCK))


import api_keys
api_keys.register(app)


import auth
auth.register(app)


import accounts
accounts.register(app, OUT_DIR)


import user_keys
user_keys.register(lambda: getattr(_tl, "jid", None))
groq_api_key = user_keys.key
try:
    import goal_timing
    goal_timing._key = user_keys.key
except ImportError:
    pass


@app.route("/api/jobs/<jid>", methods=["GET"])
def job_status(jid):
    job = get_job(jid)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.route("/api/jobs/<jid>/cancel", methods=["POST"])
def cancel_job(jid):
    job = get_job(jid)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job.get("status") not in ("queued", "running"):
        return jsonify({"status": job.get("status")}), 200
    if jid not in _RUNNING:      # e.g. the server was restarted while it was running
        update_job(jid, status="error", cancelled=True,
                   step="Stopped (this job was no longer running)", pct=100)
        return jsonify({"status": "stopped"}), 200
    _CANCEL[jid] = True
    update_job(jid, step="Stopping...")
    return jsonify({"status": "stopping"}), 202


@app.route("/files/<jid>/<filename>", methods=["GET"])
def serve_clip(jid, filename):
    if not JID_RE.match(jid or "") or not CLIP_RE.match(filename or ""):
        abort(404)
    directory = os.path.join(OUT_DIR, jid)
    file_path = os.path.join(directory, filename)
    if not os.path.isfile(file_path):
        abort(404)
    return send_from_directory(directory, filename, as_attachment=False)


if football is not None:
    from types import SimpleNamespace
    football.register(app, SimpleNamespace(
        JOBS=JOBS, JOBS_LOCK=JOBS_LOCK, OUT_DIR=OUT_DIR, BASE=BASE,
        update_job=update_job, get_job=get_job, save_meta=save_meta,
        download=download, transcribe=transcribe, render_clip=render_clip,
        unique_filename=unique_filename, remove_sources=remove_sources,
        begin=lambda jid: (setattr(_tl, "jid", jid), _RUNNING.add(jid)),
        end=lambda jid: (_RUNNING.discard(jid), _CANCEL.pop(jid, None)),
        running_jobs=lambda: bool(_RUNNING),
        cancelled=cancelled, check_cancel=check_cancel, JobCancelled=JobCancelled,
        url_ok=is_public_url,
    ))


import youtube_post
youtube_post.register(app)
import video_fix
video_fix.register(app)
import stream_mode
stream_mode.register(app)
import game_mode
game_mode.register(app)
import social_post
social_post.register(app)
import upload_post
upload_post.register(app)
import edit_mode
edit_mode.register(app, globals())
import home_ui
home_ui.register(app, OUT_DIR, _RUNNING)


if __name__ == "__main__":
    app.run(host=HOST, port=PORT, threaded=True)
