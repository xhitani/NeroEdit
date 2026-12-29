"""Keeps each account's jobs private. A job without an owner file belongs to the first account."""
import json
import os
import re

from flask import jsonify, redirect, request, session

import auth

OUT = [""]
JOB_PATH = re.compile(r"^/(?:api/jobs|api/football/jobs|files|football/debug)/([^/]+)")
PAGES = ("/", "/stream", "/game", "/football", "/login", "/signup", "/logout", "/favicon.ico",
         "/api/jobs", "/api/football/jobs",
         "/api/groq-key", "/api/groq-key/test")
AREAS = ("/api/jobs/", "/api/football/jobs/", "/files/", "/football/debug/", "/static/")


def _owner():
    return next(iter(auth._users()), None)          # the first account created


def owns(jid):
    """True if the logged-in user may see this job."""
    try:
        with open(os.path.join(OUT[0], jid, "owner"), encoding="utf-8") as f:
            name = f.read().strip()
    except OSError:
        name = _owner()
    return name == session.get("nero_user")


def register(app, out_dir):
    OUT[0] = out_dir

    @app.before_request
    def keep_private():
        user, path = session.get("nero_user"), request.path
        if user not in auth._users():
            return None                              # auth.py already handles visitors
        if ".." in path:
            return jsonify({"error": "Not found"}), 404
        found = JOB_PATH.match(path)
        if found and found.group(1) != "recent":
            jid = found.group(1)
            if not re.fullmatch(r"[0-9a-f]{8}", jid) or (os.path.isdir(os.path.join(OUT[0], jid)) and not owns(jid)):
                return jsonify({"error": "Job not found"}), 404
        if user != _owner():
            if path == "/signup":
                return redirect("/")
            if path not in PAGES and not path.startswith(AREAS):
                return jsonify({"error": "Only the owner account can use this."}), 403
        return None

    @app.after_request
    def remember_owner(resp):
        user = session.get("nero_user")
        if not user:
            return resp
        try:
            if request.method == "POST" and request.path in ("/api/jobs", "/api/football/jobs") and resp.status_code == 202:
                jid = (resp.get_json(silent=True) or {}).get("id", "")
                if re.fullmatch(r"[0-9a-f]{8}", jid):
                    os.makedirs(os.path.join(OUT[0], jid), exist_ok=True)
                    with open(os.path.join(OUT[0], jid, "owner"), "w", encoding="utf-8") as f:
                        f.write(user)
            elif resp.status_code == 200 and resp.mimetype == "text/html" and not resp.direct_passthrough:
                # job IDs and settings saved in the browser must not follow to another account
                own = "false" if user != _owner() else "true"
                script = ("<script>try{var u=%s,p=localStorage.getItem('neUser');"
                          "if(p!==u){if(p!==null||!%s)localStorage.clear();localStorage.setItem('neUser',u)}}catch(e){}</script>"
                          % (json.dumps(user), own))
                if own == "false":
                    script += "<style>#so-acc{display:none!important}</style>"
                html = resp.get_data(as_text=True)
                resp.set_data(re.sub(r"<head[^>]*>", lambda m: m.group(0) + script, html, count=1))
        except OSError as e:
            print("[accounts] could not record the job owner:", e, flush=True)
        return resp
