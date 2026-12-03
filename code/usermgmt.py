"""Benutzerverwaltung im Admin-Bereich (/admin?tab=users).

Der Admin sieht alle User und kann pro User:
  aktivieren / deaktivieren   users.is_active (deaktiviert = kein Login, laufende
                              Anmeldungen enden sofort, Daten bleiben erhalten)
  Rollen vergeben / entziehen ROLES unten; "admin" ist die Spalte users.is_admin,
                              alle weiteren Rollen stehen in der Tabelle user_roles
  löschen                     Profil, Motorräder, Fotos immer; Sessions/Runden
                              nur auf Wunsch, sonst bleiben sie ohne Besitzer
  neu anlegen                 E-Mail + Startpasswort, sofort bestätigt

Schutz: Ein Admin kann sich selbst weder deaktivieren noch löschen noch die
Admin-Rolle entziehen. So gibt es immer mindestens einen Admin.

webserver.py ruft panel_html() für den Tab, handle_post() für POST /admin/users/...
und is_active() bei jeder Anmeldung auf (auch mobile.py). Das Schema (Spalte
users.is_active, Tabelle user_roles) ergänzt _ensure() beim ersten Zugriff.
"""
from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import quote

import debuglog
from texts import T

# Rollen: (id, Text-Schlüssel). Neue Rollen hier anhängen; die Rechte dazu
# prüft der Code später über user_roles(db, user_id).
ROLES = [
    ("admin", "admin.users.role.admin"),
]
ROLE_IDS = {r for r, _ in ROLES}

_BACK = "/admin?tab=users"


def _e(s) -> str:
    return html.escape(str(s or ""), quote=True)


def _short(ts: str) -> str:
    return (ts or "").replace("T", " ").replace("+00:00", "")[:16]


# ---------------------------------------------------------------- Datenbank
# Schema wird beim ersten Zugriff additiv ergänzt (bestehende User bleiben aktiv).

_schema_ok = False


def _ensure(db) -> None:
    global _schema_ok
    if _schema_ok:
        return
    with db._cur() as cur:
        cur.execute("PRAGMA table_info(users)")
        if "is_active" not in {r[1] for r in cur.fetchall()}:
            cur.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
        cur.execute("CREATE TABLE IF NOT EXISTS user_roles ("
                    " user_id INTEGER NOT NULL,"
                    " role TEXT NOT NULL,"
                    " PRIMARY KEY (user_id, role),"
                    " FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE)")
    _schema_ok = True


def is_active(db, user_id) -> bool:
    """False nur, wenn der User existiert und deaktiviert ist."""
    _ensure(db)
    with db._cur() as cur:
        cur.execute("SELECT is_active FROM users WHERE id = ?", (int(user_id),))
        row = cur.fetchone()
    return not row or bool(row[0])


def list_users(db) -> list:
    """Alle User: Status, Rollen, Fahrername, Anzahl Sessions, letzter Login."""
    _ensure(db)
    with db._cur() as cur:
        cur.execute(
            "SELECT u.id, u.email, u.is_admin, u.is_active, u.email_verified, "
            "  u.created_at, COALESCE(p.driver_name, '') AS driver_name, "
            "  (SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id) AS session_count, "
            "  (SELECT MAX(e.created_at) FROM events e "
            "     WHERE e.user_id = u.id AND e.kind = 'login') AS last_login "
            "FROM users u LEFT JOIN profiles p ON p.user_id = u.id "
            "ORDER BY u.email")
        users = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT user_id, role FROM user_roles ORDER BY role")
        roles: dict = {}
        for r in cur.fetchall():
            roles.setdefault(r["user_id"], []).append(r["role"])
    for u in users:
        u["roles"] = (["admin"] if u["is_admin"] else []) + roles.get(u["id"], [])
    return users


def user_roles(db, user_id) -> list:
    """Rollen eines Users, z. B. für spätere Rechteprüfungen."""
    _ensure(db)
    with db._cur() as cur:
        cur.execute("SELECT is_admin FROM users WHERE id = ?", (int(user_id),))
        row = cur.fetchone()
        if not row:
            return []
        cur.execute("SELECT role FROM user_roles WHERE user_id = ? ORDER BY role", (int(user_id),))
        return (["admin"] if row["is_admin"] else []) + [r["role"] for r in cur.fetchall()]


def set_active(db, user_id, active: bool) -> None:
    _ensure(db)
    with db._cur() as cur:
        cur.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if active else 0, int(user_id)))


def set_role(db, user_id, role: str, on: bool) -> None:
    """Rolle vergeben/entziehen. "admin" ist die Spalte is_admin."""
    _ensure(db)
    if role == "admin":
        db.set_admin(user_id, on)
        return
    with db._cur() as cur:
        if on:
            cur.execute("INSERT OR IGNORE INTO user_roles (user_id, role) VALUES (?, ?)",
                        (int(user_id), role))
        else:
            cur.execute("DELETE FROM user_roles WHERE user_id = ? AND role = ?", (int(user_id), role))


def delete_user(db, user_id, with_sessions: bool):
    """User löschen. Profil, Motorräder und Rollen gehen per FK-Cascade mit.
    Sessions (mit Runden) nur bei with_sessions, sonst bleiben sie ohne
    Besitzer (user_id = NULL). Liefert die Dateien, die danach von der
    Platte müssen, oder None, wenn es den User nicht gibt."""
    _ensure(db)
    uid = int(user_id)
    with db._cur() as cur:
        cur.execute("SELECT id FROM users WHERE id = ?", (uid,))
        if not cur.fetchone():
            return None
        cur.execute("SELECT image_path FROM profiles WHERE user_id = ? "
                    "UNION ALL SELECT image_path FROM bikes WHERE user_id = ?", (uid, uid))
        images = [r[0] for r in cur.fetchall() if r[0]]
        files, n = [], 0
        if with_sessions:
            cur.execute("SELECT file_path FROM sessions WHERE user_id = ?", (uid,))
            rows = cur.fetchall()
            n = len(rows)
            files = [r[0] for r in rows if r[0]]
            cur.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
        cur.execute("DELETE FROM users WHERE id = ?", (uid,))
    return {"images": images, "files": files, "sessions": n}


# ---------------------------------------------------------------- Anzeige

_CSS = """
<style>
.um-new{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1.4fr) auto auto;gap:12px;align-items:end;
  background:var(--bg-2);border:1px solid var(--line);padding:16px 20px;margin:0 0 24px}
.um-new .field{display:flex;flex-direction:column;gap:4px;min-width:0}
.um-new label{font-family:'JetBrains Mono',monospace;font-size:10px;color:var(--ink-faint);letter-spacing:.15em;text-transform:uppercase}
.um-new input[type=email],.um-new input[type=password]{background:var(--bg);border:1px solid var(--line);color:var(--ink);
  font-family:'JetBrains Mono',monospace;font-size:12px;padding:8px 10px;outline:none}
.um-new input:focus{border-color:var(--accent)}
.um-new .chk{display:flex;gap:6px;align-items:center;font-size:12px;color:var(--ink-dim);padding-bottom:8px}
.um-title{font-family:'JetBrains Mono',monospace;font-size:11px;letter-spacing:.15em;color:var(--ink-faint);
  text-transform:uppercase;margin:0 0 8px}
.event-row.user-row{grid-template-columns:130px minmax(0,1.5fr) 230px minmax(0,1fr) minmax(0,1.3fr);align-items:center}
.user-row .col-meta{font-family:'JetBrains Mono',monospace;font-size:11px;color:var(--ink-dim);line-height:1.6;white-space:nowrap}
.user-row .col-roles{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.user-row .col-actions{display:flex;flex-wrap:wrap;gap:6px;justify-content:flex-end;align-items:center}
.user-row form{display:inline-flex;gap:6px;align-items:center;margin:0}
.user-row.inactive .col-who,.user-row.inactive .col-meta{opacity:.5}
.role-btn{font-family:'JetBrains Mono',monospace;font-size:10px;letter-spacing:.12em;padding:3px 10px;cursor:pointer;
  border-radius:2px;background:transparent;color:var(--ink-faint);border:1px dashed var(--line)}
.role-btn:hover{color:var(--accent);border-color:var(--accent)}
.role-btn.on{background:rgba(0,212,255,.12);color:var(--report-color);border:1px solid rgba(0,212,255,.3)}
.role-btn.on:hover{border-color:var(--fail-color);color:var(--fail-color)}
.role-btn[disabled]{cursor:default;opacity:.7}
.um-del{font-size:11px;color:var(--ink-dim);display:inline-flex;gap:4px;align-items:center}
@media (max-width:900px){.um-new{grid-template-columns:1fr}.event-row.user-row{grid-template-columns:1fr}
  .user-row .col-actions{justify-content:flex-start}}
</style>
"""

_FLASH = {
    "created": "admin.users.ok.created",
    "activated": "admin.users.ok.activated",
    "deactivated": "admin.users.ok.deactivated",
    "role_on": "admin.users.ok.role_on",
    "role_off": "admin.users.ok.role_off",
    "deleted": "admin.users.ok.deleted",
}


def flash_html(qs) -> str:
    """Erfolgsmeldung nach einer Aktion (?ok=<code>&who=<email>)."""
    code = (qs.get("ok", [""])[0] or "")
    if code not in _FLASH:
        return ""
    who = qs.get("who", [""])[0]
    return f'<div class="flash">{_e(T(_FLASH[code], email=who))}</div>'


def count_text(users) -> str:
    active = sum(1 for u in users if u["is_active"])
    return T("admin.users.count", n=len(users), active=active, inactive=len(users) - active)


def panel_html(users, me) -> str:
    parts = [_CSS]

    # Neuen User anlegen
    role_checks = "".join(
        f'<label class="chk"><input type="checkbox" name="role" value="{r}"> {_e(T(k))}</label>'
        for r, k in ROLES)
    parts.append(
        '<div class="um-title">@@t:admin.users.new@@</div>'
        '<form class="um-new" method="POST" action="/admin/users/create" autocomplete="off">'
        '  <div class="field"><label>@@t:admin.users.email@@</label>'
        '    <input type="email" name="email" required maxlength="200"></div>'
        '  <div class="field"><label>@@t:admin.users.password@@</label>'
        '    <input type="password" name="password" required minlength="6" autocomplete="new-password"></div>'
        f'  {role_checks}'
        '  <button type="submit" class="btn small">@@t:admin.users.create@@</button>'
        '</form>')

    if not users:
        parts.append('<div class="empty-state"><div class="icon">∅</div>'
                     '<div class="label">@@t:admin.users.empty@@</div></div>')
        return "".join(parts)

    rows = []
    for u in users:
        uid = int(u["id"])
        is_me = uid == int(me["id"])
        active = bool(u["is_active"])
        # Status
        if not active:
            status = '<span class="pill pill-fail">@@t:admin.users.st.inactive@@</span>'
        elif not u["email_verified"]:
            status = '<span class="pill pill-adhoc">@@t:admin.users.st.unverified@@</span>'
        else:
            status = '<span class="pill pill-ok">@@t:admin.users.st.active@@</span>'
        # Wer
        name = u["driver_name"]
        me_tag = ' <span style="color:var(--accent);font-size:11px">@@t:admin.users.me@@</span>' if is_me else ""
        who = (f'<a href="/profile/{uid}" target="_blank" rel="noopener" '
               f'style="color:var(--ink);font-family:JetBrains Mono;text-decoration:none">{_e(u["email"])}</a>{me_tag}'
               + (f'<br><span style="color:var(--ink-dim);font-size:11px">{_e(name)}</span>' if name else ""))
        # Meta
        n = int(u["session_count"] or 0)
        meta = (f'@@t:admin.users.created@@ {_e(_short(u["created_at"]))}<br>'
                f'@@t:admin.users.last_login@@ {_e(_short(u["last_login"])) or "—"}<br>'
                + _e(T("admin.users.sessions", n=n)))
        # Rollen: ein Knopf pro Rolle, an = vergeben (Klick entzieht)
        role_forms = []
        for r, key in ROLES:
            on = r in u["roles"]
            locked = is_me and r == "admin" and on
            title = T("admin.users.role.self") if locked else T(
                "admin.users.role.revoke" if on else "admin.users.role.grant")
            role_forms.append(
                f'<form method="POST" action="/admin/users/{uid}/role">'
                f'<input type="hidden" name="role" value="{r}">'
                f'<input type="hidden" name="on" value="{0 if on else 1}">'
                f'<button type="submit" class="role-btn{" on" if on else ""}" title="{_e(title)}"'
                f'{" disabled" if locked else ""}>{_e(T(key))}</button></form>')
        roles_html = "".join(role_forms)
        # Aktionen
        actions = []
        if not is_me:
            if active:
                actions.append(
                    f'<form method="POST" action="/admin/users/{uid}/deactivate">'
                    f'<button type="submit" class="btn small secondary">@@t:admin.users.deactivate@@</button></form>')
            else:
                actions.append(
                    f'<form method="POST" action="/admin/users/{uid}/activate">'
                    f'<button type="submit" class="btn small">@@t:admin.users.activate@@</button></form>')
            confirm = T("admin.users.confirm_delete", email=u["email"])
            with_sess = (f'<label class="um-del" title="@@t:admin.users.with_sessions_hint@@">'
                         f'<input type="checkbox" name="with_sessions" value="1"> '
                         f'{_e(T("admin.users.with_sessions", n=n))}</label>') if n else ""
            actions.append(
                f'<form method="POST" action="/admin/users/{uid}/delete" '
                f'onsubmit="return confirm({_e(_js(confirm))})">{with_sess}'
                f'<button type="submit" class="btn small danger">@@t:admin.users.delete@@</button></form>')
        rows.append(
            f'<div class="event-row user-row{"" if active else " inactive"}" '
            f'data-kind="{"user_active" if active else "user_inactive"}">'
            f'  <div class="col-kind">{status}</div>'
            f'  <div class="col-who">{who}</div>'
            f'  <div class="col-meta">{meta}</div>'
            f'  <div class="col-roles">{roles_html}</div>'
            f'  <div class="col-actions">{"".join(actions)}</div>'
            '</div>')
    parts.append('<div class="event-list">' + "".join(rows) + '</div>')
    return "".join(parts)


def _js(s: str) -> str:
    import json
    return json.dumps(s, ensure_ascii=False)


# ---------------------------------------------------------------- Aktionen

_ROUTE = re.compile(r"^/admin/users/(?:(create)|(\d+)/(activate|deactivate|role|delete))/?$")


def _field(form, name) -> str:
    v = form.get(name, "")
    if isinstance(v, list):
        v = v[0] if v else ""
    return v if isinstance(v, str) else ""


def _fields(form, name) -> list:
    v = form.get(name, [])
    if isinstance(v, str):
        v = [v]
    return [x for x in v if isinstance(x, str)]


def handle_post(h, path: str):
    """POST /admin/users/... — h ist der WebHandler."""
    from webserver import AppState, parse_form, delete_profile_image

    me = h._current_user()
    if not me:
        return h._redirect("/login?next=" + quote(_BACK))
    if not me["is_admin"]:
        return h._send_text(404, "404 Not Found")
    m = _ROUTE.match(path)
    if not m:
        return h._send_text(404, "404 Not Found")
    try:
        form = parse_form(h) if h.headers.get("Content-Type") else {}
    except Exception as e:
        return _err(h, T("err.generic", e=e))
    db = AppState.db
    ip = h._client_ip()

    if m.group(1):  # neuer User
        email = _field(form, "email").strip().lower()
        password = _field(form, "password")
        roles = [r for r in _fields(form, "role") if r in ROLE_IDS]
        try:
            uid = db.create_user(email=email, password=password, is_admin="admin" in roles)
        except ValueError as e:
            return _err(h, str(e))
        for r in roles:
            if r != "admin":
                set_role(db, uid, r, True)
        debuglog.log("action.admin.user.create", user=me["email"], ip=ip, target=email, roles=",".join(roles))
        return _ok(h, "created", email)

    uid, action = int(m.group(2)), m.group(3)
    target = db.get_user(uid)
    if not target:
        return _err(h, T("admin.users.err.not_found"))
    email = target["email"]
    is_me = uid == int(me["id"])

    if action in ("activate", "deactivate"):
        if is_me:
            return _err(h, T("admin.users.err.self"))
        set_active(db, uid, action == "activate")
        debuglog.log(f"action.admin.user.{action}", user=me["email"], ip=ip, target=email)
        return _ok(h, action + "d", email)

    if action == "role":
        role = _field(form, "role")
        on = _field(form, "on") == "1"
        if role not in ROLE_IDS:
            return _err(h, T("admin.users.err.role"))
        if is_me and role == "admin" and not on:
            return _err(h, T("admin.users.err.self"))
        set_role(db, uid, role, on)
        debuglog.log("action.admin.user.role", user=me["email"], ip=ip, target=email, role=role, on=on)
        return _ok(h, "role_on" if on else "role_off", email)

    # delete
    if is_me:
        return _err(h, T("admin.users.err.self"))
    with_sessions = _field(form, "with_sessions") == "1"
    res = delete_user(db, uid, with_sessions)
    if res is None:
        return _err(h, T("admin.users.err.not_found"))
    for img in res["images"]:
        delete_profile_image(img)
    for fp in res["files"]:
        _remove_file(fp)
    debuglog.log("action.admin.user.delete", user=me["email"], ip=ip, target=email,
                 sessions_deleted=res["sessions"])
    return _ok(h, "deleted", email)


def _remove_file(fp: str) -> None:
    """Originaldatei einer Session löschen, leeren Ordner mit (wie beim Löschen einer Runde)."""
    from webserver import AppState, _path_is_inside
    try:
        p = Path(fp)
        if not p.is_absolute():
            p = AppState.data_dir / p
        if not _path_is_inside(p, AppState.originals_dir):
            return
        if p.is_file():
            p.unlink()
        if p.parent.is_dir() and not any(p.parent.iterdir()):
            p.parent.rmdir()
    except (OSError, AttributeError):
        pass


def _ok(h, code: str, email: str):
    return h._redirect(f"{_BACK}&ok={code}&who=" + quote(email))


def _err(h, msg: str):
    return h._redirect(f"{_BACK}&error=" + quote(msg))
