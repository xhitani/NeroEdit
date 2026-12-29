"""Render one vertical clip with the clips-buts camera. Run with clips-buts' own Python."""
import os
import shutil
import subprocess
import sys
import tempfile

root, video, a, b, goal, out, ass, norm, fade = sys.argv[1:]
video, out = os.path.abspath(video), os.path.abspath(out)
ass = os.path.abspath(ass) if ass else ""
a, b, goal = float(a), float(b), float(goal)
sys.path.insert(0, root)
os.chdir(root)

import cv2
from clips_buts.cadrage import Detecteur
from clips_buts.coupe import Coupe, Morceau
from clips_buts.plans import decouper
from clips_buts.rendu import rendre_vertical

from goal_fix import SIZE, on_pitch


class OnPitch(Detecteur):
    def __call__(self, frame):
        balls, people = super().__call__(frame)
        return on_pitch(frame, balls, people), people


detector = OnPitch("yolo11s.pt", SIZE)
cap = cv2.VideoCapture(video)
duration = cap.get(cv2.CAP_PROP_FRAME_COUNT) / (cap.get(cv2.CAP_PROP_FPS) or 25.0)
b = min(b, duration)
shots = decouper(cap, max(0.0, a - 5), min(duration, b + 5), detector)
cap.release()

with tempfile.TemporaryDirectory() as tmp:
    raw = os.path.join(tmp, "raw.mp4")
    info = rendre_vertical(video, Coupe(goal, [Morceau(a, b, "action")], shots, []), raw, detector, score=True)
    print("camera: ball seen in", info["ballon_vu"], "| TV score pasted:", bool(info["score"]), flush=True)
    vf, af = [], []
    if ass:
        with open(ass, encoding="utf-8") as fh:
            text = fh.read().replace(",40,40,230,", ",40,40,380,")     # keep GOAL! below the TV score
        low = os.path.join(tmp, "goal.ass")
        with open(low, "w", encoding="utf-8") as fh:
            fh.write(text)
        vf.append(f"subtitles={low}")
    if norm == "1":
        af.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    if fade == "1":
        af += ["afade=t=in:st=0:d=0.15", f"afade=t=out:st={max(0.0, b - a - 0.25):.2f}:d=0.25"]
    if not (vf or af):
        shutil.move(raw, out)
    else:
        cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", raw]
        cmd += ["-vf", ",".join(vf), "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                "-pix_fmt", "yuv420p"] if vf else ["-c:v", "copy"]
        cmd += ["-af", ",".join(af), "-c:a", "aac", "-b:a", "160k", "-ar", "48000"] if af else ["-c:a", "copy"]
        subprocess.run(cmd + ["-movflags", "+faststart", out], check=True)
