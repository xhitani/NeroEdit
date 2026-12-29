"""Sidebar "API key" window: save, test or remove the Groq key. The key is never sent back."""
import os

from flask import jsonify, request, session

def _path():
    import user_keys
    return user_keys.path_for(session.get("nero_user"))

SNIPPET = r'''<script id="ak-ui">
(function(){
  if(window.top !== window.self || window.__ak) return;
  window.__ak = 1;
  function el(tag, css, text){ var e = document.createElement(tag); e.style.cssText = css || ''; if(text) e.textContent = text; return e; }
  var BTN = 'background:#14141a;color:#dcdbe1;border:1px solid #2e2e37;border-radius:9px;padding:8px 14px;cursor:pointer';
  function open(){
    var ov = el('div', 'position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,.72);z-index:100001;display:flex;align-items:center;justify-content:center;padding:16px');
    var box = el('div', 'background:#0b0b0f;color:#dcdbe1;border:1px solid #24242d;border-radius:16px;padding:20px;width:100%;max-width:420px;font:14px/1.5 system-ui,sans-serif');
    var state = el('div', 'color:#8a8997;margin:4px 0 12px', 'Checking...');
    var input = el('input', 'width:100%;box-sizing:border-box;padding:10px;border-radius:9px;border:1px solid #2e2e37;background:#000;color:#dcdbe1');
    input.type = 'password'; input.placeholder = 'Paste a new Groq key (gsk_...)'; input.autocomplete = 'new-password';
    var msg = el('div', 'min-height:22px;margin:10px 0');
    var row = el('div', 'display:flex;gap:8px;flex-wrap:wrap');
    var save = el('button', BTN + ';background:#d19a52;color:#08080b;font-weight:700', 'Save');
    var test = el('button', BTN, 'Test'), del = el('button', BTN, 'Remove'), close = el('button', BTN, 'Close');
    [save, test, del, close].forEach(function(b){ b.type = 'button'; row.appendChild(b); });
    [el('div', 'font-weight:700;font-size:16px', 'Groq API key'), state, input, msg, row].forEach(function(x){ box.appendChild(x); });
    ov.appendChild(box); document.body.appendChild(ov); input.focus();
    function show(d){
      state.textContent = d.set ? 'Saved key ends in ' + d.last4 : 'No key saved';
      if(d.env) state.textContent += '. A GROQ_API_KEY variable is set and overrides the saved key.';
    }
    function call(url, body){
      msg.textContent = 'Working...';
      var opt = body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {};
      return fetch(url, opt).then(function(r){ return r.json(); }).then(function(d){
        msg.textContent = d.error || d.message || '';
        msg.style.color = d.error ? '#d97a7a' : '#5fb37c';
        if('set' in d) show(d);
      }).catch(function(){ msg.textContent = 'Could not reach the app.'; });
    }
    save.onclick = function(){ call('/api/groq-key', {key: input.value}).then(function(){ input.value = ''; }); };
    test.onclick = function(){ call('/api/groq-key/test', {key: input.value}); };
    del.onclick = function(){ if(confirm('Remove the saved Groq key?')) call('/api/groq-key', {remove: true}); };
    close.onclick = function(){ ov.remove(); };
    ov.onclick = function(e){ if(e.target === ov) ov.remove(); };
    call('/api/groq-key');
  }
  var tries = 0, timer = setInterval(function(){
    var acc = document.getElementById('so-acc');
    if(!acc && ++tries < 12) return;
    clearInterval(timer);
    var b = document.createElement('a');
    b.textContent = 'API key'; b.href = '#';
    b.onclick = function(e){ e.preventDefault(); open(); };
    if(acc){ b.className = acc.className; b.style.cursor = 'pointer'; acc.after(b); }
    else { b.style.cssText = 'position:fixed;left:16px;bottom:16px;z-index:9999;' + BTN + ';text-decoration:none'; document.body.appendChild(b); }
  }, 500);
})();
</script>'''


def _file_key():
    try:
        with open(_path(), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _status(message=""):
    key = _file_key()
    return jsonify({"set": bool(key), "last4": key[-4:] if len(key) > 8 else "", "message": message,
                    "env": _path().endswith(".groq_key") and bool((os.environ.get("GROQ_API_KEY") or "").strip())})


def _valid(key):
    return 20 <= len(key) <= 200 and key.isascii() and key.replace("_", "").replace("-", "").isalnum()


def register(app):
    @app.route("/api/groq-key", methods=["GET"])
    def groq_key_status():
        return _status()

    @app.route("/api/groq-key", methods=["POST"])
    def groq_key_save():
        if not request.is_json:                       # blocks forms posted from other websites
            return jsonify({"error": "JSON required"}), 415
        data = request.get_json(silent=True) or {}
        if data.get("remove"):
            if os.path.exists(_path()):
                os.remove(_path())
            return _status("Key removed.")
        key = str(data.get("key") or "").strip()
        if not _valid(key):
            return jsonify({"error": "That does not look like an API key. Nothing was changed."}), 400
        fd = os.open(_path() + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key)
        os.replace(_path() + ".tmp", _path())
        return _status("Saved. New jobs use this key.")

    @app.route("/api/groq-key/test", methods=["POST"])
    def groq_key_test():
        if not request.is_json:
            return jsonify({"error": "JSON required"}), 415
        key = str((request.get_json(silent=True) or {}).get("key") or "").strip() or _file_key()
        if not key:
            return jsonify({"error": "No key to test."}), 400
        try:
            from groq import Groq
            Groq(api_key=key, timeout=20, max_retries=1).models.list()
        except Exception as e:  # noqa: BLE001
            why = "Groq rejected this key." if getattr(e, "status_code", 0) == 401 else "Could not check the key with Groq."
            return jsonify({"error": why}), 400
        return jsonify({"message": "The key works."})

    @app.after_request
    def inject_key_button(resp):
        try:
            if resp.status_code == 200 and resp.mimetype == "text/html" and not resp.direct_passthrough:
                html = resp.get_data(as_text=True)
                i = html.rfind("</body>")
                if i != -1 and 'id="ak-ui"' not in html:
                    resp.set_data(html[:i] + SNIPPET + html[i:])
        except Exception:  # noqa: BLE001
            pass
        return resp
