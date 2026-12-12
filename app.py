
import os
import re
import glob
import uuid
import threading
import subprocess
import json
import urllib.request
import urllib.error
from urllib.parse import urlparse

from flask import Flask, request, jsonify, send_from_directory, render_template_string

app = Flask(__name__)

INPUT = "/data/input"
OUTPUT = "/data/output"
MUSIC = "/data/music"
MUSICGEN_API_URL = "http://host.docker.internal:8000/generate"

# FFmpeg skill location inside Docker.
SCENES_SCRIPT = "/opt/ffmpeg-skill/scripts/scenes.py"

os.makedirs(INPUT, exist_ok=True)
os.makedirs(OUTPUT, exist_ok=True)
os.makedirs(MUSIC, exist_ok=True)

jobs = {}
lock = threading.Lock()

# Only one download/edit job runs at a time because jobs share source.mp4.
processing_lock = threading.Lock()

PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Video Editor</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0b1120;color:#e5e7eb;font-family:Arial,sans-serif}
main{max-width:720px;margin:65px auto;padding:25px}
.panel{background:#151f32;padding:28px;border-radius:16px;border:1px solid #293750}
h1{margin-top:0;color:#60a5fa}
p{color:#aab7ca;line-height:1.6}
input{width:100%;padding:15px;margin:10px 0 18px;background:#0b1120;color:white;border:1px solid #34445e;border-radius:8px}
button{width:100%;padding:15px;background:#2563eb;color:white;border:0;border-radius:8px;font-weight:bold;cursor:pointer}
button:disabled{opacity:.5}
#status{margin-top:20px;padding:15px;background:#0b1120;border-radius:8px;white-space:pre-wrap;overflow-wrap:anywhere}
a{color:#60a5fa}
.small{font-size:13px}
</style>
</head>
<body>
<main>
<div class="panel">
<h1>AI Video Editor</h1>
<p>Paste an authorized YouTube video URL to download, analyze, edit and prepare social media captions.</p>

<form id="form">
<label>Video URL</label>
<input id="url" type="url" placeholder="https://youtu.be/..." required>

<label>Video / player name</label>
<input id="name" type="text" value="Neymar Jr" maxlength="60">

<button id="submit" type="submit">Download and edit video</button>
</form>

<div id="status">Ready. Waiting for a video URL.</div>

<p class="small">Output: vertical MP4 + original MusicGen soundtrack + captions for TikTok, Instagram Reels and YouTube Shorts.</p>
</div>
</main>

<script>
const form = document.getElementById('form');
const statusBox = document.getElementById('status');
const button = document.getElementById('submit');

let timer = null;

form.addEventListener('submit', async e => {
    e.preventDefault();

    if (timer) {
        clearInterval(timer);
        timer = null;
    }

    button.disabled = true;
    statusBox.textContent = 'Submitting job...';

    try {
        const response = await fetch('/api/jobs', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                url: document.getElementById('url').value,
                name: document.getElementById('name').value
            })
        });

        const data = await response.json();

        if (!response.ok) {
            throw new Error(data.error || 'Could not start job');
        }

        statusBox.textContent = 'Job started: ' + data.id;

        timer = setInterval(() => poll(data.id), 2500);
        poll(data.id);

    } catch (error) {
        statusBox.textContent = error.message;
        button.disabled = false;
    }
});

async function poll(id) {
    try {
        const response = await fetch('/api/jobs/' + id);
        const job = await response.json();

        if (!response.ok) {
            throw new Error(job.error || 'Unable to check job');
        }

        statusBox.textContent =
            job.status + (job.message ? '\\n' + job.message : '');

        if (job.status === 'completed') {
            statusBox.textContent += '\\n\\nVideo: ';

            const videoLink = document.createElement('a');
            videoLink.href = job.video_url;
            videoLink.textContent = 'Download MP4';
            statusBox.appendChild(videoLink);

            statusBox.appendChild(document.createTextNode('\\n'));

            const captionLink = document.createElement('a');
            captionLink.href = job.caption_url;
            captionLink.textContent = 'Download captions';
            statusBox.appendChild(captionLink);

            clearInterval(timer);
            timer = null;
            button.disabled = false;

        } else if (job.status === 'failed') {
            clearInterval(timer);
            timer = null;
            button.disabled = false;
        }

    } catch (error) {
        statusBox.textContent = error.message;
        clearInterval(timer);
        timer = null;
        button.disabled = false;
    }
}
</script>
</body>
</html>
"""


def valid_video_url(url):
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()

        allowed_hosts = {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "youtu.be",
            "www.youtube-nocookie.com"
        }

        return (
            parsed.scheme == "https"
            and host in allowed_hosts
        )

    except Exception:
        return False


def update_job(job_id, status, message):
    with lock:
        if job_id in jobs:
            jobs[job_id]["status"] = status
            jobs[job_id]["message"] = message


def clean_old_source_files():
    for path in glob.glob(os.path.join(INPUT, "source.*")):
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass


def find_downloaded_video():
    allowed_extensions = (
        ".mp4",
        ".mkv",
        ".webm",
        ".mov",
        ".m4v"
    )

    candidates = []

    for path in glob.glob(os.path.join(INPUT, "source.*")):
        if not os.path.isfile(path):
            continue

        if path.endswith((".part", ".ytdl")):
            continue

        if path.lower().endswith(allowed_extensions):
            if os.path.getsize(path) > 0:
                candidates.append(path)

    if not candidates:
        raise RuntimeError(
            "Download finished but no complete video file was found."
        )

    return max(candidates, key=os.path.getsize)


def download_video(url):
    template = os.path.join(INPUT, "source.%(ext)s")

    command = [
        "yt-dlp",
        "--no-playlist",
        "--js-runtimes", "deno",
        "--socket-timeout", "30",
        "--retries", "15",
        "--fragment-retries", "15",
        "--extractor-retries", "5",
        "--retry-sleep", "http:exp=2:20",
        "--retry-sleep", "fragment:exp=1:10",
        "--concurrent-fragments", "1",
        "--merge-output-format", "mp4",
        "-f", "bv*+ba/b",
        "-o", template,
        url
    ]

    subprocess.run(
        command,
        check=True,
        timeout=7200
    )


def generate_background_music(name, job_id):
    """Request a fresh instrumental football soundtrack from MusicGen."""

    for old_path in glob.glob(os.path.join(MUSIC, "generated_*.wav")):
        try:
            os.remove(old_path)
        except OSError:
            pass

    prompt = (
        "Instrumental background music for a fast-paced football and soccer "
        "highlight montage. High-energy cinematic electronic sports soundtrack, "
        "punchy drums, driving bass, rhythmic percussion, uplifting synths, "
        "exciting build-ups and impactful drops, modern stadium atmosphere, "
        "polished production, no vocals, no lyrics."
    )

    payload = json.dumps({"prompt": prompt}).encode("utf-8")

    req = urllib.request.Request(
        MUSICGEN_API_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST"
    )

    print(f"[{job_id}] Requesting background music from MusicGen...")

    try:
        with urllib.request.urlopen(req, timeout=3600) as response:
            result = json.loads(response.read().decode("utf-8"))

    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"MusicGen returned HTTP {error.code}: {detail[:300]}"
        )

    except urllib.error.URLError as error:
        raise RuntimeError(
            f"Cannot reach MusicGen service: {error.reason}"
        )

    if result.get("status") != "success":
        raise RuntimeError(f"MusicGen generation failed: {result}")

    filename = result.get("filename", "")

    if (
        not filename
        or os.path.basename(filename) != filename
        or not filename.startswith("generated_")
        or not filename.endswith(".wav")
    ):
        raise RuntimeError("MusicGen returned an invalid filename.")

    music_path = os.path.join(MUSIC, filename)

    if not os.path.isfile(music_path) or os.path.getsize(music_path) == 0:
        raise RuntimeError(
            "MusicGen reported success, but the WAV file is missing or empty."
        )

    print(
        f"[{job_id}] Music ready: {filename} "
        f"({result.get('duration_seconds', '?')} seconds)"
    )

    return music_path


def analyze_highlights(source, job_id, count=8):
    """
    Analyze a video with ffmpeg-skill and return selected
    highlight-range midpoint timestamps.
    """

    if not os.path.isfile(SCENES_SCRIPT):
        raise RuntimeError(
            "FFmpeg skill is missing from the Docker image. "
            "Check that the Dockerfile copies ffmpeg-skill."
        )

    edl_path = f"/tmp/{job_id}_highlights.edl"

    command = [
        "python3",
        SCENES_SCRIPT,
        source,
        "--highlights", str(count),
        "--rank-by", "audio",
        "--max-scene", "4",
        "--edl", edl_path,
        "--json-brief"
    ]

    print(f"[{job_id}] Running FFmpeg skill scene analysis...")

    try:
        subprocess.run(
            command,
            check=True,
            timeout=1800
        )

        if not os.path.isfile(edl_path):
            raise RuntimeError(
                "FFmpeg skill completed without generating an EDL file."
            )

        moments = []

        with open(edl_path, "r", encoding="utf-8") as file:
            for line in file:
                line = line.strip()

                if not line or "-" not in line:
                    continue

                try:
                    start_text, end_text = line.split("-", 1)
                    start = float(start_text)
                    end = float(end_text)

                    if start >= 0 and end > start:
                        moments.append((start + end) / 2)

                except ValueError:
                    continue

        if not moments:
            raise RuntimeError(
                "No usable highlight moments were found."
            )

        print(
            f"[{job_id}] Selected {len(moments)} moments: {moments}"
        )

        return moments

    finally:
        try:
            if os.path.exists(edl_path):
                os.remove(edl_path)
        except OSError:
            pass


def generate_captions(name, job_id):
    display_name = name.strip() or "Highlights"
    title = display_name.upper()

    captions = f"""{title} — SOCIAL MEDIA CAPTIONS

TIKTOK

Pure magic. {display_name} doing what they do best! ⚡🔥

#Football #Skills #FootballTikTok #Highlights

INSTAGRAM REELS

Football is an art. Watch {display_name} show their talent! ⚽✨

What's your favorite moment?

#Football #FootballSkills #FootballReels #Highlights

YOUTUBE SHORTS

{display_name} — incredible football moments! 🔥

Watch until the end and tell us your favorite moment.

#Football #Shorts #Highlights

NOTE

These are starter caption templates, not AI-generated descriptions.
Review them and make sure they accurately describe the finished video before posting.
"""

    safe_name = re.sub(
        r"[^a-zA-Z0-9_-]+",
        "_",
        display_name
    ).strip("_") or "highlights"

    caption_filename = f"{safe_name}_{job_id[:8]}_captions.txt"
    caption_path = os.path.join(OUTPUT, caption_filename)

    with open(caption_path, "w", encoding="utf-8") as file:
        file.write(captions)

    return caption_filename


def run_job(job_id, url, name):

    try:
        update_job(
            job_id,
            "queued",
            "Waiting for another job to finish, if necessary..."
        )

        with processing_lock:

            # 1. Download YouTube video
            update_job(
                job_id,
                "downloading",
                "Downloading source video with yt-dlp..."
            )

            clean_old_source_files()
            download_video(url)

            source = find_downloaded_video()

            # 2. Analyze highlights using ffmpeg-skill
            update_job(
                job_id,
                "analyzing",
                "Analyzing scenes and selecting highlight moments..."
            )

            moments = analyze_highlights(
                source,
                job_id,
                count=8
            )

            # 3. Generate MusicGen soundtrack
            update_job(
                job_id,
                "music",
                "Skipping music (original audio only)..."
            )

            print(f"[{job_id}] Rendering without music (original audio only)")

            # 4. Prepare output
            safe_name = re.sub(
                r"[^a-zA-Z0-9_-]+",
                "_",
                name
            ).strip("_") or "highlights"

            output_name = f"{safe_name}_{job_id[:8]}.mp4"
            output_path = os.path.join(OUTPUT, output_name)

            if os.path.exists(output_path):
                os.remove(output_path)

            # 5. Render selected moments with existing editor
            update_job(
                job_id,
                "editing",
                f"Rendering {len(moments)} selected highlights with FFmpeg..."
            )

            command = [
                "python3",
                "/app/edit.py",
                source,
                output_path,
                "--clips", str(len(moments)),
                "--clip-len", "4",
                "--lead", "0.5",
                "--name", name,
                "--no-music",
                "--chrono",
                "--moments"
            ]

            command.extend(
                [f"{moment:.3f}" for moment in moments]
            )

            subprocess.run(
                command,
                check=True,
                timeout=7200
            )

            # 6. Validate rendered video
            if not os.path.isfile(output_path):
                raise RuntimeError(
                    "Editing finished but the output video was not created."
                )

            if os.path.getsize(output_path) == 0:
                raise RuntimeError("The generated video is empty.")

            # 7. Generate captions
            update_job(
                job_id,
                "captions",
                "Preparing captions for TikTok, Instagram and YouTube Shorts..."
            )

            caption_filename = generate_captions(name, job_id)

            with lock:
                jobs[job_id]["video"] = output_name
                jobs[job_id]["caption"] = caption_filename
                jobs[job_id]["status"] = "completed"
                jobs[job_id]["message"] = (
                    f"Video ready! {len(moments)} highlight moments selected, "
                    "MusicGen soundtrack added and captions generated."
                )

    except subprocess.TimeoutExpired:
        update_job(
            job_id,
            "failed",
            "Processing timed out. Try a shorter source video."
        )

    except subprocess.CalledProcessError as error:
        update_job(
            job_id,
            "failed",
            f"A download, analysis or editing command failed "
            f"(exit code {error.returncode}). Check Docker logs."
        )

    except Exception as error:
        update_job(
            job_id,
            "failed",
            str(error)[:500]
        )


@app.route("/")
def home():
    return render_template_string(PAGE)


@app.route("/api/jobs", methods=["POST"])
def create_job():

    data = request.get_json(silent=True) or {}

    raw_url = data.get("url") or ""
    raw_name = data.get("name") or "Highlights"

    if not isinstance(raw_url, str):
        return jsonify(error="Invalid video URL."), 400

    if not isinstance(raw_name, str):
        return jsonify(error="Invalid video name."), 400

    url = raw_url.strip()
    name = raw_name.strip()[:60] or "Highlights"

    if not valid_video_url(url):
        return jsonify(
            error="Please provide an HTTPS YouTube or youtu.be URL."
        ), 400

    job_id = uuid.uuid4().hex

    with lock:
        jobs[job_id] = {
            "status": "queued",
            "message": "Job queued.",
            "video": None,
            "caption": None
        }

    thread = threading.Thread(
        target=run_job,
        args=(job_id, url, name),
        daemon=True
    )

    thread.start()

    return jsonify(id=job_id), 202


@app.route("/api/jobs/<job_id>")
def job_status(job_id):

    with lock:
        job = jobs.get(job_id)

        if not job:
            return jsonify(error="Job not found"), 404

        result = dict(job)

    if result["status"] == "completed":
        result["video_url"] = f"/download/{result['video']}"
        result["caption_url"] = f"/download/{result['caption']}"

    return jsonify(result)


@app.route("/download/<path:filename>")
def download(filename):
    return send_from_directory(
        OUTPUT,
        filename,
        as_attachment=True
    )


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=5000,
        threaded=True
    )
