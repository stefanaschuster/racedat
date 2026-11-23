# Racedat

Telemetrie-Rundenvergleich für Motorrad-/Auto-Logger (AiM, MoTeC, RaceBox, Starlane, I2M, 2D).
Läuft als nativeAI-App (FastAPI/uvicorn, SQLite, Vanilla-JS).

## Layout
```
code/app.py            Einstiegspunkt (uvicorn app:app), bindet webserver.WebHandler an FastAPI
code/webserver.py      Seiten, API, Auth (unverändert aus der Standalone-Version)
code/static/           ausgelieferte JS-Assets
code/webapp/           HTML-Templates
code/mail/             Mail-Vorlagen (Betreff + Text, optional HTML), siehe code/mail/LIESMICH.txt
code/migrate_data.py   Datenübernahme vom alten Server
code/requirements.txt  gepinnte Abhängigkeiten
code/.env.example      Konfiguration (-> .env im App-Verzeichnis)
data/                  Laufzeitdaten ($APP_DATA, nicht im Repo)
legacy/                alte Deploy-Dateien (Caddy/systemd)
```

## Unterschiede zur Standalone-Version
- Upload-Limit **50 MB** (`MAX_UPLOAD_MB`; der nativeAI-Proxy muss es zulassen, Standard dort 10 MB; vorher 70 MB).
- Registrierungsmails über die **Brevo-HTTPS-API** (kein SMTP). Braucht freigeschaltetes Internet und `BREVO_API_KEY` (API-Key, nicht SMTP-Key).
- Konfiguration über `.env` statt `config.json`.

## Datenmigration
App einmal starten lassen, dann **stoppen**:
```
python3 code/migrate_data.py --src /var/lap_compare --dst <App>/data --dry-run
python3 code/migrate_data.py --src /var/lap_compare --dst <App>/data
```
Die DB wird WAL-sicher kopiert, Dateipfade umgeschrieben, `server_secret` bleibt erhalten (Logins gültig), nichts wird überschrieben.

## Zwei Sprachen (Deutsch/Englisch)
- Alle Texte stehen in `code/static/texts.json` (`{"de": {...}, "en": {...}}`), im Code nur Schlüssel.
- Sprache pro Anfrage: Cookie `ir_lang` (gilt für die ganze Domain), sonst `Accept-Language`, sonst Englisch (`code/texts.py`).
- Serverseitig: `T("key", name=…)`; in HTML-Vorlagen und den großen Seiten (Datenviewer, Coach, Vergleich) Marker
  `@@t:key@@` (Text), `@@h:key@@` (mit HTML), `@@j:key@@` (JS-String), `@@a:key@@` (JS-String in HTML-Attributen).
  `texts.tr()` setzt sie beim Ausliefern ein; gespeicherte Reports bleiben so zweisprachig.
- Umschalter DE | EN oben rechts: Desktop über `/sprache/<de|en>?next=…`, Handy-Ansicht (`/m`) über `static/i18n.js`.
- Mails (`code/mail/*.txt|html`) enthalten ebenfalls nur Marker und gehen in der Sprache der Anfrage raus.
- Rechtstexte auf Englisch mit Hinweis, dass nur die deutsche Fassung verbindlich ist; `legal_data.js` kennt
  `betriebsart_en` und `stand_en`.
- Daten aus der Datenbank (Strecken, Fahrer, Notizen, Kanalnamen aus Logger-Dateien) werden nicht übersetzt.
