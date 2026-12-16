"""Run TalkNet on one clip and return a speaking score for every face."""
import os
import pickle
import subprocess
import sys
import tempfile
import time

TALKNET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "third_party", "talknet")
FPS = 25.0  # TalkNet resamples video to 25 fps


def analyze(video, a, b, should_stop=lambda: False):
    """Return [{"t", "cx", "cy", "score"}] with t relative to a. score > 0 means talking."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}",
                        "-i", os.path.abspath(video), "-c:v", "libx264", "-preset", "veryfast",
                        "-crf", "18", "-c:a", "aac", os.path.join(tmp, "clip.mp4")], check=True)
        log_path = os.path.join(tmp, "talknet.log")
        with open(log_path, "w") as log:
            proc = subprocess.Popen(
                [sys.executable, "demoTalkNet.py", "--videoName", "clip",
                 "--videoFolder", tmp, "--device", "cuda"],
                cwd=TALKNET, stdout=log, stderr=subprocess.STDOUT)
            while proc.poll() is None:
                if should_stop():
                    proc.kill()
                    proc.wait()
                    raise RuntimeError("cancelled")
                time.sleep(0.4)
        if proc.returncode != 0:
            with open(log_path, errors="replace") as log:
                raise RuntimeError("TalkNet failed: " + log.read()[-1500:])
        work = os.path.join(tmp, "clip", "pywork")
        with open(os.path.join(work, "tracks.pckl"), "rb") as f:
            tracks = pickle.load(f)
        with open(os.path.join(work, "scores.pckl"), "rb") as f:
            scores = pickle.load(f)

    faces = []
    for track, score in zip(tracks, scores):
        frames, boxes = track["track"]["frame"], track["track"]["bbox"]
        n = min(len(frames), len(score))
        for i in range(n):
            x1, y1, x2, y2 = boxes[i]
            window = score[max(0, i - 2):min(n, i + 3)]  # light smoothing
            faces.append({"t": float(frames[i]) / FPS,
                          "cx": float(x1 + x2) / 2, "cy": float(y1 + y2) / 2,
                          "score": float(sum(window) / len(window))})
    return faces


if __name__ == "__main__":
    faces = analyze(sys.argv[1], 0.0, 30.0)
    for sec in range(30):
        now = [f for f in faces if sec <= f["t"] < sec + 1]
        talking = sorted({round(f["cx"], -2) for f in now if f["score"] > 0})
        if now:
            print(f"{sec:2d}s  talking face at x = {talking or 'nobody'}")
