"""Login for NeroEdit. The first visitor creates the owner account; after that only
someone already logged in can create more."""
import datetime
import json
import os
import re
import secrets
import threading
import time

from flask import jsonify, redirect, request, session
from markupsafe import escape
from werkzeug.security import check_password_hash, generate_password_hash

DATA = os.environ.get("CLIPPER_DATA") or os.path.dirname(os.path.abspath(__file__))
USERS = os.path.join(DATA, "users.json")
SECRET = os.path.join(DATA, ".session_key")
LOCK = threading.Lock()
FAILS = {}                                     # ip -> [count, time of last failure]

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>NeroEdit: @TITLE@</title><style>
:root{color-scheme:dark}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#000;color:#dcdbe1;font:15px/1.5 system-ui,sans-serif}
form{width:100%;max-width:340px;margin:16px;background:#0b0b0f;border:1px solid #24242d;border-radius:16px;padding:24px;display:flex;flex-direction:column;gap:12px}
h1{margin:0;font-size:1.25rem}p{margin:0;color:#8a8997;font-size:.85rem}.err{color:#d97a7a}a{color:#d19a52}
input{padding:11px;border-radius:9px;border:1px solid #2e2e37;background:#000;color:#dcdbe1;font-size:1rem}
button{padding:11px;border:0;border-radius:9px;background:#d19a52;color:#08080b;font-weight:700;cursor:pointer}</style></head><body>
<form method="post"><h1>@TITLE@</h1><p>@NOTE@</p><p class="err">@ERROR@</p>
<input type="hidden" name="csrf" value="@CSRF@">
<input name="username" placeholder="Username" autocomplete="username" required autofocus>
<input name="password" type="password" placeholder="Password" autocomplete="@AUTO@" required>
@CONFIRM@<button>@TITLE@</button><p>@LINK@</p></form></body></html>"""

LOGOUT = """<script id="na-ui">(function(){
  if(window.top !== window.self) return;
  var tries = 0, timer = setInterval(function(){
    var acc = document.getElementById('so-acc');
    if(!acc && ++tries < 12) return;
    clearInterval(timer);
    var b = document.createElement('a');
    b.textContent = 'Log out'; b.href = '#';
    b.onclick = function(e){ e.preventDefault(); var f = document.createElement('form'); f.method = 'post'; f.action = '/logout'; document.body.appendChild(f); f.submit(); };
    if(acc){ b.className = acc.className; b.style.cursor = 'pointer'; acc.parentNode.appendChild(b); }
    else { b.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:9999;background:#14141a;color:#dcdbe1;border:1px solid #2e2e37;border-radius:9px;padding:8px 14px'; document.body.appendChild(b); }
  }, 500);
})();</script>"""


def _users():
    try:
        with open(USERS, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}                              # a damaged file raises: never reopen sign-up by mistake


def _private_write(path, text):
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def _page(title, note="", error="", signup=False, link=""):
    session.setdefault("csrf", secrets.token_hex(16))
    confirm = ('<input name="confirm" type="password" placeholder="Repeat password" '
               'autocomplete="new-password" required>') if signup else ""
    html = PAGE
    for k, v in (("@TITLE@", title), ("@NOTE@", note), ("@ERROR@", str(escape(error))), ("@CONFIRM@", confirm),
                 ("@CSRF@", session["csrf"]), ("@LINK@", link),
                 ("@AUTO@", "new-password" if signup else "current-password")):
        html = html.replace(k, v)
    return html


def _form_ok():
    return bool(session.get("csrf")) and secrets.compare_digest(request.form.get("csrf", ""), session["csrf"])


def _sign_in(name):
    session.clear()
    session.permanent = True
    session["nero_user"] = name


def register(app):
    os.makedirs(DATA, exist_ok=True)
    if not app.secret_key:
        if not os.path.exists(SECRET):
            _private_write(SECRET, secrets.token_hex(32))
        with open(SECRET, encoding="utf-8") as f:
            app.secret_key = f.read().strip()
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=30))

    @app.before_request
    def require_login():
        if request.path in ("/login", "/signup", "/logout"):
            return None
        if session.get("nero_user") in _users():
            return None
        if request.path.startswith("/api/"):
            return jsonify({"error": "Please log in"}), 401
        return redirect("/login")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not _users():
            return redirect("/signup")
        error = ""
        if request.method == "POST":
            fails = FAILS.setdefault(request.remote_addr, [0, 0.0])
            if fails[0] >= 5 and time.time() - fails[1] < 60:
                error = "Too many tries. Wait one minute."
            elif not _form_ok():
                error = "The page expired. Try again."
            else:
                name = request.form.get("username", "").strip().lower()
                stored = _users().get(name)
                if stored and check_password_hash(stored, request.form.get("password", "")):
                    FAILS.pop(request.remote_addr, None)
                    _sign_in(name)
                    return redirect("/")
                fails[0], fails[1] = fails[0] + 1, time.time()
                error = "Wrong username or password."
        return _page("Log in", error=error)

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        first = not _users()
        if not first and session.get("nero_user") not in _users():
            return redirect("/login")
        error = ""
        if request.method == "POST":
            name = request.form.get("username", "").strip().lower()
            password = request.form.get("password", "")
            with LOCK:
                users = _users()
                if not _form_ok():
                    error = "The page expired. Try again."
                elif not re.fullmatch(r"[a-z0-9_.-]{3,32}", name):
                    error = "Username: 3 to 32 letters, numbers, dot, dash or underscore."
                elif name in users:
                    error = "That username is taken."
                elif len(password) < 8:
                    error = "Password: at least 8 characters."
                elif password != request.form.get("confirm", ""):
                    error = "The passwords do not match."
                elif first and users:
                    return redirect("/login")
                else:
                    users[name] = generate_password_hash(password)
                    _private_write(USERS, json.dumps(users))
                    _sign_in(name)
                    return redirect("/")
        note = "Create the owner account." if first else "Add another account."
        return _page("Sign up", note=note, error=error, signup=True,
                     link="" if first else '<a href="/">Back</a>')

    @app.route("/logout", methods=["POST"])
    def logout():
        if "nero_user" in session:
            session.clear()
        return redirect("/login")

    @app.after_request
    def inject_logout(resp):
        try:
            if (resp.status_code == 200 and resp.mimetype == "text/html" and not resp.direct_passthrough
                    and request.path not in ("/login", "/signup") and session.get("nero_user")):
                html = resp.get_data(as_text=True)
                i = html.rfind("</body>")
                if i != -1 and 'id="na-ui"' not in html:
                    resp.set_data(html[:i] + LOGOUT + html[i:])
        except Exception:  # noqa: BLE001
            pass
        return resp
