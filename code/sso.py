"""Racedat als Anmeldung für andere Apps (Single Sign-on): race-tracker, jahresplaner.

Die App schickt den Browser auf GET /sso/<app>?next=<pfad>. Ist der Nutzer hier
nicht angemeldet, zeigt racedat seine Anmeldeseite und kommt danach hierher zurück.
Dann leitet racedat auf <URL der App>/sso?token=… weiter.

Token: <base64url(JSON)>.<hex HMAC-SHA256(SSO_SECRET, "rt-sso1." + Teil 1)>
JSON:  {v:1, aud:<app>, uid, email, name, admin, iat, exp (+60 s), nonce, next}
Die App prüft Signatur, Empfänger (aud), Ablauf und Einmaligkeit selbst, ohne racedat zu fragen.

.env:  RACETRACKER_URL   z. B. https://race-tracker.instant-run.com
       JAHRESPLANER_URL  z. B. https://racingkalender.de
       SSO_SECRET        gleicher Wert wie in der .env der Apps
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

import mobile
import webserver as ws

router = APIRouter()
TOKEN_TTL = 60
APPS = {"race-tracker": "RACETRACKER_URL", "jahresplaner": "JAHRESPLANER_URL"}   # App → .env-Schlüssel ihrer Adresse


def _local(p: str) -> str:
    p = str(p or "/")
    return p if p.startswith("/") and not p.startswith("//") and "\\" not in p and len(p) <= 200 else "/"


def make_token(secret: str, user: dict, name: str, next_path: str, aud: str = "race-tracker") -> str:
    t = int(time.time())
    d = {"v": 1, "aud": aud, "uid": int(user["id"]), "email": user["email"], "name": name,
         "admin": bool(user["is_admin"]), "iat": t, "exp": t + TOKEN_TTL, "nonce": secrets.token_hex(16),
         "next": _local(next_path)}
    body = base64.urlsafe_b64encode(json.dumps(d, separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new(secret.encode(), b"rt-sso1." + body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{mac}"


@router.get("/sso/{app}")
def sso_app(app: str, request: Request, next: str = "/") -> Response:
    secret = os.environ.get("SSO_SECRET", "").strip()
    target = os.environ.get(APPS.get(app, "-"), "").strip().rstrip("/")
    if app not in APPS or not secret or not target:
        return Response("Not found", status_code=404, media_type="text/plain")
    nxt = _local(next)
    user = mobile.current_user(request)
    if not user:
        here = f"/sso/{app}?next=" + quote(nxt, safe="")
        return RedirectResponse("/login?next=" + quote(here, safe=""), status_code=303)
    try:
        ws.AppState.db.add_event(kind="sso_" + app.replace("-", "_"), user_id=user["id"], user_email=user["email"],
                                 ip_address=(request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
                                 or (request.client.host if request.client else ""),
                                 detail=f"next={nxt}")
    except Exception:
        pass
    tok = make_token(secret, user, mobile.display_name(user["id"]), nxt, app)
    return RedirectResponse(f"{target}/sso?token={tok}", status_code=303,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


__all__ = ["router"]
