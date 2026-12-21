"""Stops videos from holding connections open (the page freezes when the browser runs out of them)."""
import os
import re

CHUNK = 4 * 1024 * 1024


def register(app):
    from flask import request

    @app.before_request
    def short_ranges():
        if request.path.startswith("/files/"):
            m = re.fullmatch(r"bytes=(\d+)-", request.environ.get("HTTP_RANGE", ""))
            if m:   # "from here to the end" becomes "the next 4 MB"
                start = int(m.group(1))
                request.environ["HTTP_RANGE"] = f"bytes={start}-{start + CHUNK - 1}"


if __name__ == "__main__":
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "podcast_app_directed.py")
    code = open(p, encoding="utf-8").read()
    anchor = "youtube_post.register(app)\n"
    assert anchor in code, "Install youtube_post.py first"
    if "video_fix.register" not in code:
        open(p, "w", encoding="utf-8").write(
            code.replace(anchor, anchor + "import video_fix\nvideo_fix.register(app)\n", 1))
    print("installed")
