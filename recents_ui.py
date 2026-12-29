"""Sidebar Recents: list, pin, rename, project, hide and delete jobs."""
import glob
import json
import os
import re
import shutil

from flask import jsonify, request

ID_RE = re.compile(r"[0-9a-f]{8}")

SNIPPET = r'''<style id="rj-style">
#rj-box{margin:16px 0 0;padding:0;max-height:max(120px,calc(100vh - 360px));overflow-y:auto;scrollbar-width:thin;scrollbar-color:#2a2a33 transparent}
#rj-box .rj-h{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:0 13px 6px;font-size:.78rem;color:#8a8997}
.rj-f{max-width:120px;background:#14141a;color:#dcdbe1;border:1px solid #24242d;border-radius:7px;font-size:.72rem;padding:2px 4px}
#rj-pbox{margin:16px 0 0;padding:0}
#rj-pbox .rj-h{padding:0 13px 6px;font-size:.78rem;color:#8a8997}
.rj-on{background:rgba(255,255,255,.1)}
.rj-n{flex:none;font-size:.75rem;color:#7d7c89}
.rj-r{display:flex;align-items:center;gap:10px;padding:7px 13px;border-radius:9px;color:#dcdbe1;font-size:.88rem;cursor:pointer;user-select:none}
.rj-r:hover,.rj-r:focus-visible{background:rgba(255,255,255,.07);outline:none}
.rj-r svg{flex:none;width:18px;height:18px;stroke:#8a8997}
.rj-t{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rj-p{flex:none;display:flex}
.rj-p svg{width:13px;height:13px;fill:#8a8997;stroke:none}
.rj-d{flex:none;width:8px;height:8px;border-radius:50%;background:#5a5966}
.rj-k{display:none;flex:none;width:22px;height:18px;align-items:center;justify-content:center;background:none;border:0;border-radius:6px;color:#dcdbe1;cursor:pointer;font-size:1rem;line-height:1;padding:0}
.rj-k:hover{background:rgba(255,255,255,.12)}
.rj-r:hover .rj-d,.rj-r:focus-within .rj-d{display:none}
.rj-r:hover .rj-k,.rj-r:focus-within .rj-k{display:flex}
@media(hover:none){.rj-d{display:none}.rj-k{display:flex}}
.rj-running{background:#d19a52;animation:rjp 1.4s infinite}
.rj-done{background:#5fb37c}
.rj-interrupted{background:#e0b341}
.rj-error{background:#d97a7a}
@keyframes rjp{50%{opacity:.35}}
.rj-menu{position:fixed;z-index:100000;min-width:230px;max-width:320px;max-height:80vh;overflow-y:auto;background:#1f1f24;border:1px solid #2e2e37;border-radius:14px;padding:8px;box-shadow:0 18px 40px rgba(0,0,0,.6);font:14px/1.4 system-ui,sans-serif;color:#e6e5ea}
.rj-i{display:flex;align-items:center;justify-content:space-between;gap:20px;padding:9px 12px;border-radius:8px;cursor:pointer}
.rj-i:hover{background:rgba(255,255,255,.08)}
.rj-key{color:#7d7c89;font-size:.8rem}
.rj-sub::after{content:'\203A';color:#7d7c89;font-size:1.1rem}
.rj-bad{color:#e07a7a}
.rj-s{height:1px;background:#2e2e37;margin:6px 4px}
.rj-ov{position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,.72);z-index:99999;display:flex;align-items:center;justify-content:center;padding:20px}
.rj-m{background:#0b0b0f;border:1px solid #24242d;border-radius:16px;max-width:920px;width:100%;max-height:90vh;overflow:auto;padding:18px;color:#dcdbe1;position:relative;font:14px/1.5 system-ui,sans-serif}
.rj-mh{font-weight:600;margin:0 80px 12px 0}
.rj-x{position:absolute;top:14px;right:14px;background:#14141a;color:#dcdbe1;border:1px solid #24242d;border-radius:8px;padding:6px 12px;cursor:pointer}
.rj-g{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:14px}
.rj-g video{width:100%;aspect-ratio:9/16;background:#000;border-radius:10px}
.rj-g a{color:#d19a52;font-weight:600;font-size:.85rem}
</style>
<script id="rj-recents">
(function(){
  if(window.top !== window.self || window.__rjRecents) return;
  window.__rjRecents = 1;
  var NAMES = ['Podcast clips', 'Football goals', 'Stream clips', 'Game clips'];
  var ICON = '<svg viewBox="0 0 24 24" fill="none" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.5 8.5 0 0 1-12.6 7.4L3 20.5l1.7-4.9A8.5 8.5 0 1 1 21 11.5z"/></svg>';
  var PIN = '<svg viewBox="0 0 24 24"><path d="M9 3h6l-1 6 3 3v2h-5v6l-1 1-1-1v-6H5v-2l3-3z"/></svg>';
  var box = document.createElement('div');
  box.id = 'rj-box';
  box.style.display = 'none';
  var head = document.createElement('div');
  head.className = 'rj-h';
  var ht = document.createElement('span');
  ht.textContent = 'Recents';
  head.appendChild(ht);
  var pbox = document.createElement('div');
  pbox.id = 'rj-pbox';
  pbox.style.display = 'none';
  var list = document.createElement('div');
  box.appendChild(head);
  box.appendChild(list);
  var seen = '', project = '', projects = [], counts = {};
  try{ project = localStorage.getItem('rjProject') || ''; }catch(e){}
  var FOLDER = '<svg viewBox="0 0 24 24" fill="none" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>';
  function setProject(n){
    project = n;
    try{ localStorage.setItem('rjProject', project); }catch(e){}
    load(true);
  }
  function renderProjects(){
    while(pbox.firstChild) pbox.removeChild(pbox.firstChild);
    if(!projects.length){ pbox.style.display = 'none'; return; }
    var h = document.createElement('div');
    h.className = 'rj-h';
    h.textContent = 'Projects';
    pbox.appendChild(h);
    projects.forEach(function(n){
      var r = document.createElement('div');
      r.className = 'rj-r' + (n === project ? ' rj-on' : '');
      r.setAttribute('role', 'button');
      r.tabIndex = 0;
      r.title = n;
      r.innerHTML = FOLDER;
      var t = document.createElement('span');
      t.className = 'rj-t';
      t.textContent = n;
      var c = document.createElement('span');
      c.className = 'rj-n';
      c.textContent = counts[n] || '';
      r.appendChild(t);
      r.appendChild(c);
      r.onclick = function(){ setProject(n === project ? '' : n); };
      r.onkeydown = function(e){
        if(e.key === 'Enter' || e.key === ' '){ e.preventDefault(); setProject(n === project ? '' : n); }
      };
      pbox.appendChild(r);
    });
    pbox.style.display = '';
  }

  function txt(e){ return (e.textContent || '').replace(/\s+/g, ' ').trim(); }

  function findLast(){
    var last = null, els = document.querySelectorAll('a'), i, k, e;
    for(i = 0; i < els.length; i++){
      if(NAMES.indexOf(txt(els[i])) >= 0) last = els[i];
    }
    if(last) return last;
    els = document.querySelectorAll('button,li,div,span');
    for(k = 0; k < els.length; k++){
      e = els[k];
      if(box.contains(e) || pbox.contains(e) || NAMES.indexOf(txt(e)) < 0) continue;
      last = e;
    }
    if(!last) return null;
    var t = txt(last);
    while(last.parentElement && txt(last.parentElement) === t) last = last.parentElement;
    return last;
  }

  function place(){
    var last = findLast();
    if(!last) return;
    if(pbox.previousElementSibling !== last) last.after(pbox);
    if(box.previousElementSibling !== pbox) pbox.after(box);
  }

  function viewer(j){
    var ov = document.createElement('div');
    ov.className = 'rj-ov';
    var m = document.createElement('div');
    m.className = 'rj-m';
    var h = document.createElement('div');
    h.className = 'rj-mh';
    h.textContent = j.title;
    var x = document.createElement('button');
    x.type = 'button';
    x.className = 'rj-x';
    x.textContent = 'Close';
    var g = document.createElement('div');
    g.className = 'rj-g';
    g.textContent = 'Loading...';
    m.appendChild(h);
    m.appendChild(x);
    m.appendChild(g);
    ov.appendChild(m);
    document.body.appendChild(ov);
    function onKey(e){ if(e.key === 'Escape') close(); }
    function close(){ document.removeEventListener('keydown', onKey); ov.remove(); }
    document.addEventListener('keydown', onKey);
    x.onclick = close;
    ov.onclick = function(e){ if(e.target === ov) close(); };
    fetch('/api/jobs/' + j.id).then(function(r){ return r.json(); }).then(function(d){
      g.textContent = '';
      (d.clips || []).forEach(function(c){
        var u = c.url || (c.file ? '/files/' + j.id + '/' + c.file : '');
        if(!u) return;
        var w = document.createElement('div');
        var v = document.createElement('video');
        v.controls = true;
        v.preload = 'metadata';
        v.src = u;
        var t = document.createElement('div');
        t.textContent = c.title || c.file || 'Clip';
        var a = document.createElement('a');
        a.href = u;
        a.download = '';
        a.textContent = 'Download';
        w.appendChild(v);
        w.appendChild(t);
        w.appendChild(a);
        g.appendChild(w);
      });
      if(!g.firstChild) g.textContent = 'No finished clips in this job.';
    }).catch(function(){ g.textContent = 'Could not load this job.'; });
  }

  function pageLoad(id){
    var fb = (location.pathname.replace(/\/+$/, '') || '/') === '/football';
    var btn = document.getElementById(fb ? 'load' : 'load-jid-btn');
    if(!btn) return false;
    var inp = fb ? document.getElementById('jobid') : null, p = btn.parentElement, n, all, i;
    for(n = 0; p && n < 4 && !inp; n++, p = p.parentElement){
      all = p.querySelectorAll('input');
      for(i = 0; i < all.length; i++){
        if(/job|jid|id/i.test((all[i].id || '') + ' ' + (all[i].placeholder || '') + ' ' + (all[i].name || ''))){ inp = all[i]; break; }
      }
      if(!inp && all.length === 1) inp = all[0];
    }
    if(!inp) return false;
    inp.value = id;
    inp.dispatchEvent(new Event('input', {bubbles: true}));
    inp.dispatchEvent(new Event('change', {bubbles: true}));
    btn.click();
    return true;
  }

  function pathFor(j){
    var key = j.kind === 'football' ? 'football' : (j.layout || 'podcast');
    return {football: '/football', stream: '/stream', game: '/game'}[key] || '/';
  }

  function openJob(j){
    var path = pathFor(j);
    var here = location.pathname.replace(/\/+$/, '') || '/';
    if(here === path && pageLoad(j.id)) return;
    location.href = path + '?job=' + encodeURIComponent(j.id);
  }

  function post(id, what, body){
    return fetch('/api/jobs/' + id + '/' + what, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body || {})
    }).then(function(r){
      return r.json().then(function(d){
        if(!r.ok) throw new Error(d.error || 'Request failed');
        return d;
      });
    });
  }
  function patch(j, body){
    return post(j.id, 'ui', body).then(function(){ load(true); }).catch(function(e){ alert(e.message); });
  }
  function doRename(j){
    var n = prompt('Rename this job (leave empty to restore the video title):', j.title);
    if(n === null) return;
    patch(j, {name: n});
  }
  function doCopy(j){
    var u = location.origin + pathFor(j) + '?job=' + encodeURIComponent(j.id);
    function fallback(){
      var ta = document.createElement('textarea');
      ta.value = u;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try{ document.execCommand('copy'); }catch(e){}
      ta.remove();
    }
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(u).catch(fallback);
    } else { fallback(); }
  }
  function doDelete(j){
    if(!confirm('Delete "' + j.title + '"?\n\nThis permanently removes its clips and the downloaded video. It cannot be undone.')) return;
    post(j.id, 'delete').then(function(){ load(true); }).catch(function(e){ alert(e.message); });
  }

  var menu = null, menuRect = null, keys = {};
  function closeMenu(){
    if(menu){ menu.remove(); menu = null; }
    keys = {};
    document.removeEventListener('keydown', onMenuKey, true);
    document.removeEventListener('mousedown', onOutside, true);
    window.removeEventListener('resize', closeMenu);
  }
  function onOutside(e){ if(menu && !menu.contains(e.target)) closeMenu(); }
  function onMenuKey(e){
    if(!menu) return;
    if(e.key === 'Escape'){ e.preventDefault(); closeMenu(); return; }
    var f = keys[String(e.key).toLowerCase()];
    if(f && !e.ctrlKey && !e.metaKey && !e.altKey){ e.preventDefault(); f(); }
  }
  function act(fn){ return function(){ closeMenu(); fn(); }; }
  function item(label, key, fn, cls){
    var d = document.createElement('div');
    d.className = 'rj-i' + (cls ? ' ' + cls : '');
    d.setAttribute('role', 'menuitem');
    var l = document.createElement('span');
    l.textContent = label;
    d.appendChild(l);
    if(key){
      var k = document.createElement('span');
      k.className = 'rj-key';
      k.textContent = key === 'backspace' ? 'Backspace' : key.toUpperCase();
      d.appendChild(k);
    }
    d.onclick = fn;
    return {el: d, run: fn};
  }
  function sep(){
    var d = document.createElement('div');
    d.className = 'rj-s';
    return {el: d};
  }
  function reposition(){
    var w = menu.offsetWidth, h = menu.offsetHeight;
    var x = Math.min(menuRect.right + 8, window.innerWidth - w - 8);
    var y = Math.min(menuRect.top, window.innerHeight - h - 8);
    menu.style.left = Math.max(8, x) + 'px';
    menu.style.top = Math.max(8, y) + 'px';
  }
  function fill(rows){
    menu.textContent = '';
    rows.forEach(function(r){ menu.appendChild(r.el); });
    reposition();
  }
  function mainMenu(j){
    keys = {};
    var openNew = item('Open in new window', '', act(function(){ window.open(pathFor(j) + '?job=' + encodeURIComponent(j.id), '_blank'); }));
    var pin = item(j.pinned ? 'Unpin' : 'Pin', 'p', act(function(){ patch(j, {pinned: !j.pinned}); }));
    var ren = item('Rename', 'r', act(function(){ doRename(j); }));
    var cp = item('Copy link', 'c', act(function(){ doCopy(j); }));
    var pr = item('Add to project', '', function(){ projectMenu(j); }, 'rj-sub');
    var hide = item('Remove from Recents', '', act(function(){ patch(j, {hidden: true}); }));
    var dl = item('Delete', 'backspace', act(function(){ doDelete(j); }), 'rj-bad');
    keys.p = pin.run;
    keys.r = ren.run;
    keys.c = cp.run;
    keys.backspace = dl.run;
    keys['delete'] = dl.run;
    fill([openNew, sep(), pin, ren, cp, sep(), pr, hide, sep(), dl]);
  }
  function projectMenu(j){
    keys = {};
    var rows = [item('\u2039 Back', '', function(){ mainMenu(j); }), sep()];
    projects.forEach(function(n){
      rows.push(item((j.project === n ? '\u2713 ' : '') + n, '', act(function(){ patch(j, {project: n}); })));
    });
    rows.push(item('New project...', '', act(function(){
      var n = prompt('New project name:');
      if(n && n.trim()) patch(j, {project: n.trim()});
    })));
    if(j.project){
      rows.push(sep());
      rows.push(item('Remove from project', '', act(function(){ patch(j, {project: ''}); })));
    }
    fill(rows);
  }
  function openMenu(j, rect){
    closeMenu();
    menu = document.createElement('div');
    menu.className = 'rj-menu';
    menu.setAttribute('role', 'menu');
    menuRect = rect;
    document.body.appendChild(menu);
    mainMenu(j);
    document.addEventListener('keydown', onMenuKey, true);
    document.addEventListener('mousedown', onOutside, true);
    window.addEventListener('resize', closeMenu);
  }

  function row(j){
    var r = document.createElement('div');
    r.className = 'rj-r';
    r.title = j.title + (j.project ? '  [' + j.project + ']' : '');
    r.setAttribute('role', 'button');
    r.tabIndex = 0;
    r.innerHTML = ICON;
    var t = document.createElement('span');
    t.className = 't rj-t';
    t.textContent = j.title;
    r.appendChild(t);
    if(j.pinned){
      var p = document.createElement('span');
      p.className = 'rj-p';
      p.innerHTML = PIN;
      r.appendChild(p);
    }
    var d = document.createElement('i');
    d.className = 'rj-d rj-' + String(j.status).replace(/[^a-z]/g, '');
    d.title = j.status;
    var k = document.createElement('button');
    k.type = 'button';
    k.className = 'rj-k';
    k.textContent = '\u22EF';
    k.title = 'More';
    k.setAttribute('aria-label', 'More options');
    k.onclick = function(e){ e.stopPropagation(); openMenu(j, k.getBoundingClientRect()); };
    r.appendChild(d);
    r.appendChild(k);
    r.onclick = function(){ openJob(j); };
    r.oncontextmenu = function(e){ e.preventDefault(); openMenu(j, {right: e.clientX, top: e.clientY}); };
    r.onkeydown = function(e){
      if(e.target !== r) return;
      if(e.key === 'Enter' || e.key === ' '){ e.preventDefault(); openJob(j); }
      else if(e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')){
        e.preventDefault();
        openMenu(j, r.getBoundingClientRect());
      }
    };
    return r;
  }

  function load(force){
    if(document.hidden && !force) return;
    var url = '/api/jobs/recent' + (project ? '?project=' + encodeURIComponent(project) : '');
    fetch(url).then(function(r){ return r.json(); }).then(function(d){
      var jobs = d.jobs || [];
      var sig = JSON.stringify(d) + '|' + project;
      if(sig === seen && !force) return;
      seen = sig;
      projects = d.projects || [];
      if(project && projects.indexOf(project) < 0){
        project = '';
        try{ localStorage.removeItem('rjProject'); }catch(e){}
        load(true);
        return;
      }
      counts = d.counts || {};
      ht.textContent = project ? 'Recents \u00b7 ' + project : 'Recents';
      renderProjects();
      while(list.firstChild) list.removeChild(list.firstChild);
      jobs.forEach(function(j){ list.appendChild(row(j)); });
      box.style.display = (jobs.length || project) ? '' : 'none';
    }).catch(function(){});
  }

  var q = '';
  try{ q = new URLSearchParams(location.search).get('job') || ''; }catch(e){}
  var path0 = location.pathname.replace(/\/+$/, '') || '/';
  if(/^[0-9a-f]{8}$/.test(q) && ['/', '/stream', '/game', '/football'].indexOf(path0) >= 0){
    var n0 = 0, t0 = setInterval(function(){
      if(pageLoad(q)){
        clearInterval(t0);
        try{ history.replaceState(null, '', location.pathname); }catch(e){}
      } else if(++n0 > 20){
        clearInterval(t0);
        viewer({id: q, title: 'Job ' + q});
      }
    }, 250);
  }

  var tries = 0;
  var iv = setInterval(function(){ place(); if(++tries > 40) clearInterval(iv); }, 500);
  place();
  load(true);
  setInterval(load, 5000);
})();
</script>'''


def register(app, ctx):
    OUT_DIR = ctx["OUT_DIR"]
    IN_DIR = ctx["IN_DIR"]
    RUNNING = ctx["RUNNING"]
    JOBS = ctx["JOBS"]
    LOCK = ctx["JOBS_LOCK"]

    def read_ui(jid):
        try:
            with open(os.path.join(OUT_DIR, jid, "ui.json"), encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def write_ui(jid, d):
        path = os.path.join(OUT_DIR, jid, "ui.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, path)

    @app.route("/api/jobs/recent", methods=["GET"])
    def recent_jobs_api():
        rows = []
        try:
            names = os.listdir(OUT_DIR)
        except OSError:
            names = []
        for name in names:
            if not ID_RE.fullmatch(name):
                continue
            path = os.path.join(OUT_DIR, name, "meta.json")
            try:
                mtime = os.path.getmtime(path)
                with open(path, encoding="utf-8") as f:
                    m = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict):
                continue
            import accounts
            if not accounts.owns(name):
                continue
            ui = read_ui(name)
            if ui.get("hidden"):
                continue
            status = m.get("status") or ""
            if status in ("queued", "running"):
                status = "running" if name in RUNNING else "interrupted"
            elif status == "error" and m.get("cancelled"):
                status = "interrupted"
            elif status not in ("done", "interrupted"):
                status = "error"
            title = str(m.get("title") or "").strip()
            if not title or re.match(r"https?://", title, re.I):
                title = "Untitled job"
            custom = str(ui.get("name") or "").strip()
            rows.append({
                "id": name, "kind": m.get("kind") or "podcast", "layout": m.get("layout") or "podcast",
                "title": (custom or title)[:200], "status": status, "clips": len(m.get("clips") or []),
                "pinned": bool(ui.get("pinned")), "project": str(ui.get("project") or "")[:60],
                "t": m.get("created") or mtime,
            })
        rows.sort(key=lambda r: r["t"], reverse=True)
        projects = sorted({r["project"] for r in rows if r["project"]}, key=str.lower)
        want = (request.args.get("project") or "").strip()
        if want:
            out = [r for r in rows if r["project"] == want][:200]
        else:
            pinned = [r for r in rows if r["pinned"]]
            out = pinned + [r for r in rows if not r["pinned"]][:20]
        counts = {n: sum(1 for r in rows if r["project"] == n) for n in projects}
        return jsonify({"jobs": out, "projects": projects, "counts": counts})

    @app.route("/api/jobs/<jid>/ui", methods=["POST"])
    def job_ui(jid):
        if not ID_RE.fullmatch(jid) or not os.path.isdir(os.path.join(OUT_DIR, jid)):
            return jsonify({"error": "Job not found"}), 404
        p = request.get_json(silent=True) or {}
        ui = read_ui(jid)
        if "name" in p:
            ui["name"] = str(p["name"] or "").strip()[:200]
        if "project" in p:
            ui["project"] = str(p["project"] or "").strip()[:60]
        if "pinned" in p:
            ui["pinned"] = bool(p["pinned"])
        if "hidden" in p:
            ui["hidden"] = bool(p["hidden"])
        write_ui(jid, ui)
        return jsonify({"ok": True})

    @app.route("/api/jobs/<jid>/delete", methods=["POST"])
    def job_delete(jid):
        d = os.path.join(OUT_DIR, jid)
        if not ID_RE.fullmatch(jid) or not os.path.isdir(d):
            return jsonify({"error": "Job not found"}), 404
        if jid in RUNNING:
            return jsonify({"error": "This job is still running. Stop it first."}), 409
        shutil.rmtree(d, ignore_errors=True)
        for f in glob.glob(os.path.join(IN_DIR, "job_%s.*" % jid)):
            try:
                os.remove(f)
            except OSError:
                pass
        with LOCK:
            JOBS.pop(jid, None)
        return jsonify({"ok": True})

    @app.after_request
    def inject_recents(resp):
        try:
            if resp.status_code == 200 and resp.mimetype == "text/html" and not resp.direct_passthrough:
                html = resp.get_data(as_text=True)
                if "rj-recents" not in html:
                    i = html.rfind("</body>")
                    if i != -1:
                        resp.set_data(html[:i] + SNIPPET + html[i:])
        except Exception:
            pass
        return resp
