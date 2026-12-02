"""Passwort vergessen: Link per Mail, neues Passwort setzen.

GET  /forgot          Formular (E-Mail)
POST /forgot          Link verschicken; Antwort immer gleich (verrät nicht, ob es die Adresse gibt)
GET  /reset?token=…   Formular (neues Passwort, zweimal)
POST /reset           Passwort setzen, Link verbrauchen, anmelden

Der Link gilt 1 Stunde und nur einmal. In der Datenbank steht nur der SHA-256-Hash des Tokens
(Tabelle pw_resets). Ein neuer Link macht ältere Links desselben Kontos ungültig. Wer den Link
aus der Mail öffnet, hat Zugriff auf das Postfach: eine noch unbestätigte Adresse gilt danach
als bestätigt.
"""
from __future__ import annotations

import hashlib
import html
import secrets
import time
from http import HTTPStatus
from urllib.parse import quote

import debuglog
import mailer
from texts import T

TTL_SECONDS = 3600
COOLDOWN_SECONDS = 60                    # höchstens eine Mail pro Minute und Konto

_SCHEMA = ("CREATE TABLE IF NOT EXISTS pw_resets ("
           " token_hash TEXT PRIMARY KEY,"
           " user_id INTEGER NOT NULL,"
           " expires INTEGER NOT NULL,"
           " created INTEGER NOT NULL)")


def _ws():
    import webserver                     # erst zur Laufzeit (webserver importiert dieses Modul)
    return webserver


def _db():
    db = _ws().AppState.db
    with db._cur() as cur:
        cur.execute(_SCHEMA)
        cur.execute("DELETE FROM pw_resets WHERE expires < ?", (int(time.time()),))
    return db


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _event(kind: str, user_id=None, email: str = "", ip: str = "") -> None:
    try:
        _ws().AppState.db.add_event(kind=kind, user_id=user_id, user_email=email, ip_address=ip)
    except Exception:
        pass


def _lookup(token: str):
    """Gültiger Link → (user_id, email), sonst None."""
    if not token or len(token) > 100:
        return None
    db = _db()
    with db._cur() as cur:
        cur.execute("SELECT r.user_id, u.email FROM pw_resets r JOIN users u ON u.id = r.user_id "
                    "WHERE r.token_hash = ? AND r.expires >= ?", (_hash(token), int(time.time())))
        row = cur.fetchone()
    return (row[0], row[1]) if row else None


def _f(form: dict, key: str) -> str:
    v = form.get(key)
    return v if isinstance(v, str) else ""


def _page(h, template: str, error: str = "", **values) -> None:
    ws = _ws()
    content = ws.render_template(
        template,
        HEADER=ws.build_header_html(None, "/login"),
        ERROR_HTML=(f'<div class="error-banner active">⚠  {html.escape(error)}</div>') if error else "",
        **values)
    h._send_html(content)


# ---------- Seiten ----------

def page_forgot(h, qs) -> None:
    if h._current_user():
        return h._redirect("/sessions")
    email = qs.get("email", [""])[0][:254]
    _page(h, "forgot.html", qs.get("error", [""])[0], EMAIL=html.escape(email, quote=True))


def handle_forgot(h) -> None:
    ws = _ws()
    try:
        form = ws.parse_form(h)
    except Exception:
        return h._redirect("/forgot")
    email = _f(form, "email").strip().lower()[:254]
    ip = h._client_ip()
    if not email or "@" not in email:
        return h._redirect("/forgot?error=" + quote(T("err.email_invalid")))
    rec = ws.AppState.db.get_user_by_email(email)
    if rec:
        db = _db()
        now = int(time.time())
        with db._cur() as cur:
            cur.execute("SELECT MAX(created) FROM pw_resets WHERE user_id = ?", (rec["id"],))
            last = cur.fetchone()[0]
        if last and now - last < COOLDOWN_SECONDS:
            debuglog.log("auth.reset.cooldown", user=email, ip=ip)
        else:
            token = secrets.token_urlsafe(32)
            with db._cur() as cur:
                cur.execute("DELETE FROM pw_resets WHERE user_id = ?", (rec["id"],))
                cur.execute("INSERT INTO pw_resets (token_hash, user_id, expires, created) VALUES (?, ?, ?, ?)",
                            (_hash(token), rec["id"], now + TTL_SECONDS, now))
            try:
                cfg = mailer.smtp_config_from_app_config(ws.AppState.config)
                subject, text_body, html_body = mailer.render_mail(
                    "passwort", link=f"{ws.AppState.base_url}/reset?token={quote(token)}")
                mailer.send_mail(cfg, to_email=rec["email"], subject=subject,
                                 text_body=text_body, html_body=html_body)
                _event("pw_reset_requested", rec["id"], rec["email"], ip)
                debuglog.log("auth.reset.sent", user=email, ip=ip)
            except (mailer.MailerNotConfigured, mailer.MailSendError) as e:
                with db._cur() as cur:
                    cur.execute("DELETE FROM pw_resets WHERE user_id = ?", (rec["id"],))
                debuglog.log("auth.reset.mail_failed", level="error", user=email, ip=ip, error=str(e))
                return h._redirect("/forgot?error=" + quote(T("forgot.mail_failed"))
                                   + "&email=" + quote(email))
    else:
        debuglog.log("auth.reset.unknown", user=email, ip=ip)
    # Gleiche Antwort, ob es das Konto gibt oder nicht
    _page(h, "forgot_sent.html", EMAIL=html.escape(email))


def page_reset(h, qs) -> None:
    token = qs.get("token", [""])[0]
    found = _lookup(token)
    if not found:
        return h._redirect("/forgot?error=" + quote(T("reset.invalid")))
    _page(h, "reset.html", qs.get("error", [""])[0],
          TOKEN=html.escape(token, quote=True), EMAIL=html.escape(found[1]))


def handle_reset(h) -> None:
    ws = _ws()
    try:
        form = ws.parse_form(h)
    except Exception:
        return h._redirect("/forgot")
    token = _f(form, "token")
    password = _f(form, "password")
    password2 = _f(form, "password2")
    found = _lookup(token)
    if not found:
        return h._redirect("/forgot?error=" + quote(T("reset.invalid")))
    back = "/reset?token=" + quote(token) + "&error="
    if password != password2:
        return h._redirect(back + quote(T("register.pw_mismatch")))
    user_id, email = found
    db = ws.AppState.db
    try:
        db.update_user_password(user_id, password)
    except ValueError as e:
        return h._redirect(back + quote(str(e)))
    with db._cur() as cur:
        cur.execute("DELETE FROM pw_resets WHERE user_id = ?", (user_id,))
    db.confirm_email(user_id)            # Link kam per Mail an diese Adresse
    ip = h._client_ip()
    _event("pw_reset", user_id, email, ip)
    debuglog.log("auth.reset.done", user=email, ip=ip)
    h.send_response(HTTPStatus.SEE_OTHER)
    h._set_auth_cookie(user_id)
    h.send_header("Location", "/sessions")
    h.end_headers()
