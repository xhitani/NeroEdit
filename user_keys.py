"""One Groq key per account. Only the owner may fall back to the server's own key."""
import os

from flask import has_request_context, session

import accounts
import auth

HERE = os.path.dirname(os.path.abspath(__file__))
JOB_ID = [lambda: None]                      # tells which job the current worker thread runs


def register(job_id):
    JOB_ID[0] = job_id


def path_for(user):
    if user == accounts._owner():
        return os.path.join(HERE, ".groq_key")
    folder = os.path.join(auth.DATA, "keys")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return os.path.join(folder, f"{user}.key")


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def key():
    """The key of the logged-in user, or of the user who started the running job."""
    user = session.get("nero_user") if has_request_context() else None
    if not user:
        jid = JOB_ID[0]()
        if not jid:
            return ""
        user = _read(os.path.join(accounts.OUT[0], jid, "owner")) or accounts._owner()
    if user != accounts._owner():
        return _read(path_for(user))
    return ((os.environ.get("GROQ_API_KEY") or "").strip() or _read("/run/secrets/groq_key")
            or _read(path_for(user)))
