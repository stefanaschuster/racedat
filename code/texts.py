"""Zweisprachigkeit (Deutsch/Englisch).

Alle Texte der Oberfläche stehen in static/texts.json ({"de": {...}, "en": {...}}),
Ergänzungen einzelner Bereiche in static/texts.<bereich>.json (gleiche Form).
Die Sprache einer Anfrage kommt aus dem Cookie ir_lang (gilt für die ganze Domain),
sonst aus Accept-Language, sonst Englisch. Sie wird pro Anfrage in einer ContextVar
gesetzt; T() liest sie.

In HTML-Vorlagen (webapp/*.html und den großen Seiten-Vorlagen in report*.py, coach.py)
stehen Marker statt Texten, die tr() ersetzt:
  @@t:key@@   Text, HTML-escaped
  @@h:key@@   Text mit eigenem HTML (<b>, <a>, <br>), unverändert
  @@j:key@@   JavaScript-String-Literal inklusive Anführungszeichen
  @@a:key@@   JavaScript-String-Literal für HTML-Attribute (onclick="…"), HTML-escaped
  @@lang@@    aktuelle Sprache (de/en)
"""
import html
import json
import re
from contextvars import ContextVar
from pathlib import Path

LANGS = ("de", "en")
_STATIC = Path(__file__).resolve().parent / "static"
TEXTS: dict = json.loads((_STATIC / "texts.json").read_text("utf-8"))
# Ergänzungen einzelner Bereiche (z. B. texts.users.json für die Benutzerverwaltung):
# gleiche Form {"de": {...}, "en": {...}}, werden in TEXTS übernommen. So muss die
# große texts.json für neue Texte nicht komplett neu übertragen werden.
for _extra in sorted(_STATIC.glob("texts.*.json")):
    for _lang_code, _vals in json.loads(_extra.read_text("utf-8")).items():
        TEXTS.setdefault(_lang_code, {}).update(_vals)
_lang: ContextVar[str] = ContextVar("lang", default="de")
_here: ContextVar[str] = ContextVar("here", default="/")   # Ziel des Umschalters


def lang() -> str:
    return _lang.get()


def set_lang(code: str, here: str | None = None) -> None:
    _lang.set(code if code in LANGS else "de")
    if here is not None:
        _here.set(here)


def detect(cookie_header: str = "", accept_language: str = "") -> str:
    """Cookie ir_lang, sonst Accept-Language (höchstes q), sonst Englisch."""
    m = re.search(r"(?:^|;\s*)ir_lang=(de|en)\b", cookie_header or "")
    if m:
        return m.group(1)
    best, best_q = "en", -1.0
    for part in (accept_language or "").split(","):
        m = re.match(r"\s*([A-Za-z]{2})[\w-]*\s*(?:;\s*q=([\d.]+))?", part)
        if m and m.group(1).lower() in LANGS:
            try:
                q = float(m.group(2)) if m.group(2) else 1.0
            except ValueError:
                q = 0.0
            if q > best_q:
                best, best_q = m.group(1).lower(), q
    return best


def T(key: str, **values) -> str:
    text = TEXTS.get(_lang.get(), {}).get(key)
    if text is None:
        text = TEXTS["de"].get(key, key)
    if values:
        text = re.sub(r"\{(\w+)\}",
                      lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), text)
    return text


def js(key: str, **values) -> str:
    """Text als JavaScript-String-Literal (für eingebettete Skripte)."""
    return json.dumps(T(key, **values), ensure_ascii=False).replace("</", "<\\/")


_MARK = re.compile(r"@@([thja]):([\w.\-]+)@@")


def tr(doc: str) -> str:
    """Marker in einer HTML-Vorlage durch Texte der aktuellen Sprache ersetzen."""
    def sub(m):
        kind, key = m.group(1), m.group(2)
        if kind == "t":
            return html.escape(T(key), quote=True)
        if kind == "h":
            return T(key)
        if kind == "a":
            return html.escape(js(key), quote=True)
        return js(key)
    return _MARK.sub(sub, doc).replace("@@lang@@", _lang.get())


# Feste Kanalnamen, die der Parser beim Upload vergibt (stehen so in der DB)
_CHANNEL_KEYS = {"Höhe": "chname.altitude", "Batterie": "chname.battery"}


def channel_name(name: str) -> str:
    """Eingebaute deutsche Kanalnamen anzeigen; alle anderen Namen kommen aus der Logger-Datei."""
    key = _CHANNEL_KEYS.get(name)
    return T(key) if key else name


def lang_switch(next_url: str | None = None) -> str:
    """Umschalter DE | EN für serverseitig gerenderte Seiten (Links auf /sprache/<code>)."""
    from urllib.parse import quote
    nxt = quote(next_url or _here.get() or "/", safe="")
    cur = _lang.get()
    links = " | ".join(
        f'<b aria-current="true">{c.upper()}</b>' if c == cur
        else f'<a href="/sprache/{c}?next={nxt}" lang="{c}">{c.upper()}</a>' for c in LANGS)
    return f'<span class="lang" aria-label="{html.escape(T("lang.label"))}">{links}</span>'
