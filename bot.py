"""
Telegram-Bot für den Preisalarm (zweite Lambda-Funktion hinter einer Function URL).

Man schreibt dem Bot einfach, z.B.:
  Bitcoin unter 42000        -> Alarm setzen/ändern
  SAP über 260
  /liste                     -> alle Alarme mit aktuellem Kurs
  Kurs Bitcoin               -> aktueller Kurs
  lösche Bitcoin             -> Alarm entfernen ("lösche Bitcoin unter" = nur diese Grenze)
  /hilfe

Der Bot schreibt in dieselbe alarme.csv in S3, die der Preisalarm jede Minute liest.
Die Datei kann also weiterhin auch von Hand bearbeitet werden.

Sicherheit:
- Telegram weist sich mit einem geheimen Header aus (sonst 403).
- Nur gekoppelte Chats dürfen etwas. Koppeln: /start <TELEGRAM_CODE>
  bzw. der Link https://t.me/<botname>?start=<TELEGRAM_CODE>

Umgebungsvariablen:
  BUCKET, TELEGRAM_TOKEN, TELEGRAM_CODE, CSV_KEY (optional)
"""

import base64
import csv
import hmac
import html
import io
import json
import os
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import melden
from melden import s3

BUCKET = os.environ["BUCKET"]
CSV_KEY = os.environ.get("CSV_KEY", "alarme.csv")
TELEGRAM_CODE = os.environ.get("TELEGRAM_CODE", "").strip()

HEADERS = {"User-Agent": "Mozilla/5.0 (preisalarm-lambda)"}
FELDER = ["symbol", "name", "unter", "ueber"]

HILFE = (
    "So funktioniert's – schreib mir einfach:\n\n"
    "<b>Bitcoin unter 42000</b>\nMeldung, sobald der Kurs darunter fällt\n\n"
    "<b>SAP über 260</b>\nMeldung, sobald der Kurs darüber steigt\n\n"
    "<b>/liste</b>\nalle Alarme mit aktuellem Kurs\n\n"
    "<b>Kurs Bitcoin</b>\naktueller Kurs\n\n"
    "<b>lösche Bitcoin</b>\nAlarm entfernen"
)

ZAHL = r"(?P<zahl>\d[\d.,' ]*)\s*(?P<faktor>k|tsd|mio)?\.?\s*(?:€|eur|euro|\$|usd|dollar)?"
ART = r"(?P<art>unter|unterhalb|über|ueber|uber|oberhalb)"
RE_SETZEN = re.compile(rf"^(?P<name>.+?)\s+{ART}\s+{ZAHL}$", re.I)
RE_SETZEN_ZEICHEN = re.compile(rf"^(?P<name>.+?)\s*(?P<art>[<>])=?\s*{ZAHL}$", re.I)
RE_LOESCHEN = re.compile(
    rf"^(?:l(?:ö|oe|o)sche?n?|entferne?n?|delete)\s+(?P<name>.+?)(?:\s+{ART})?$", re.I)
RE_LOESCHEN_HINTEN = re.compile(
    rf"^(?P<name>.+?)(?:\s+{ART})?\s+(?:l(?:ö|oe|o)schen|entfernen|aus|weg)$", re.I)
RE_KURS = re.compile(r"^(?:kurs|preis|wie steht)\s+(?P<name>.+?)\??$", re.I)


# Begriffe, die keine Firma sind (Kurse in der jeweiligen Handelswährung)
BEKANNT = {
    "gold": "GC=F", "silber": "SI=F", "öl": "BZ=F", "oel": "BZ=F",
    "dax": "^GDAXI", "mdax": "^MDAXI", "s&p 500": "^GSPC", "s&p": "^GSPC",
    "nasdaq": "^IXIC", "dow jones": "^DJI", "dow": "^DJI",
    "euro": "EURUSD=X", "eur/usd": "EURUSD=X", "dollar": "EURUSD=X",
}


# ---------- Zahlen ----------
def parse_zahl(text, faktor=None):
    """'42000', '42.000', '42.000,50', '42,5', '42k' -> float (deutsche Schreibweise)."""
    t = re.sub(r"[\s']", "", text).rstrip(".,")
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")  # 42.000 = zweiundvierzigtausend
    wert = float(t)
    f = (faktor or "").lower()
    return wert * (1_000_000 if f == "mio" else 1000 if f in ("k", "tsd") else 1)


def fmt(x):
    """1234.5 -> '1.234,50', 42000 -> '42.000'."""
    stellen = 2 if abs(x) >= 1 else 6
    s = f"{x:,.{stellen}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if "," in s:
        s = s.rstrip("0") if stellen > 2 else s
        if s.endswith(",00"):
            s = s[:-3]
        s = s.rstrip(",")
    return s


def csv_zahl(x):
    return "" if x is None else f"{x:.10g}"


def waehrung(w):
    return {"EUR": "€", "USD": "$", "GBP": "£"}.get(w or "", w or "")


# ---------- alarme.csv ----------
def lade_zeilen():
    try:
        body = s3.get_object(Bucket=BUCKET, Key=CSV_KEY)["Body"].read().decode("utf-8-sig")
    except s3.exceptions.NoSuchKey:
        return []

    def zahl(x):
        x = (x or "").strip().replace(",", ".")
        return float(x) if x else None

    zeilen = []
    for z in csv.DictReader(io.StringIO(body), delimiter=";"):
        if not (z.get("symbol") or "").strip():
            continue
        zeilen.append({
            "symbol": z["symbol"].strip(),
            "name": (z.get("name") or z["symbol"]).strip(),
            "unter": zahl(z.get("unter")),
            "ueber": zahl(z.get("ueber")),
        })
    return zeilen


def speichere_zeilen(zeilen):
    out = io.StringIO()
    w = csv.writer(out, delimiter=";", lineterminator="\n")
    w.writerow(FELDER)
    for z in zeilen:
        w.writerow([z["symbol"], z["name"], csv_zahl(z["unter"]), csv_zahl(z["ueber"])])
    s3.put_object(Bucket=BUCKET, Key=CSV_KEY, Body=out.getvalue().encode("utf-8"),
                  ContentType="text/csv; charset=utf-8")


def finde_zeile(zeilen, text):
    """Sucht einen vorhandenen Alarm über Symbol oder Name ('apple' findet 'Apple (USD)')."""
    t = text.strip().casefold()

    def kurz(name):
        return re.sub(r"\s*\(.*?\)\s*$", "", name).casefold()

    for test in (lambda z: z["symbol"].casefold() == t,
                 lambda z: z["name"].casefold() == t or kurz(z["name"]) == t,
                 lambda z: len(t) >= 3 and kurz(z["name"]).startswith(t)):
        for z in zeilen:
            if test(z):
                return z
    return None


# ---------- Yahoo ----------
def _json(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=6) as r:
        return json.load(r)


def hole_meta(symbol):
    """Kurs + Währung + Name zu einem Symbol, oder None."""
    try:
        data = _json("https://query1.finance.yahoo.com/v8/finance/chart/"
                     f"{urllib.parse.quote(symbol)}?interval=1m&range=1d")
        meta = data["chart"]["result"][0]["meta"]
        return {"symbol": meta.get("symbol", symbol),
                "kurs": float(meta["regularMarketPrice"]),
                "waehrung": meta.get("currency") or "",
                "name": " ".join((meta.get("longName") or meta.get("shortName") or symbol).split())}
    except Exception as e:
        print(f"Kein Kurs für {symbol}: {e}")
        return None


def suche_symbol(text):
    """Findet zu 'Bitcoin' oder 'Rheinmetall' das passende Yahoo-Symbol samt Kurs."""
    # 1. Gängige Begriffe, bei denen die Namenssuche danebenliegt
    kuerzel = BEKANNT.get(text.strip().casefold())
    if kuerzel:
        meta = hole_meta(kuerzel)
        if meta:
            return meta
    # 2. Eindeutiges Börsenkürzel mit Sonderzeichen (BTC-EUR, SAP.DE, ^GDAXI)
    if re.fullmatch(r"[A-Za-z0-9^][A-Za-z0-9.\-=^]{0,14}", text) and re.search(r"[.\-=^]", text):
        meta = hole_meta(text.upper())
        if meta:
            return meta
    # 3. Namenssuche
    try:
        data = _json("https://query2.finance.yahoo.com/v1/finance/search?"
                     + urllib.parse.urlencode({"q": text, "quotesCount": 8, "newsCount": 0,
                                               "lang": "de-DE", "region": "DE"}))
        treffer = [q for q in data.get("quotes", []) if q.get("symbol") and q.get("quoteType") in (
            "EQUITY", "CRYPTOCURRENCY", "ETF", "INDEX", "CURRENCY", "MUTUALFUND", "FUTURE")]
    except Exception as e:
        print(f"Suche nach {text!r} fehlgeschlagen: {e}")
        treffer = []
    # Echte Aktien/ETFs vor Termingeschäften ("Apple" soll nicht den Future treffen)
    treffer.sort(key=lambda q: q["quoteType"] == "FUTURE")
    # Gibt es dieselbe Firma auch an der deutschen Börse (Xetra, in Euro), nimm die:
    # "SAP" -> SAP.DE statt der New Yorker Notierung in Dollar.
    def wort(q):
        return re.sub(r"\W", "", ((q.get("shortname") or q.get("longname") or "").split() or [""])[0]).casefold()

    # ... außer es wurde gezielt ein Kürzel geschrieben ("AAPL" bleibt die US-Aktie in Dollar)
    kuerzel_gemeint = bool(treffer) and text == treffer[0]["symbol"] and text.casefold() != wort(treffer[0])
    if (treffer and not kuerzel_gemeint and treffer[0]["quoteType"] in ("EQUITY", "ETF")
            and treffer[0].get("exchange") != "GER"):
        de = next((q for q in treffer[1:] if q.get("exchange") == "GER"
                   and q["quoteType"] == treffer[0]["quoteType"] and wort(q) == wort(treffer[0])), None)
        if de:
            treffer.remove(de)
            treffer.insert(0, de)
    for q in treffer[:3]:
        symbol = q["symbol"]
        # Krypto lieber in Euro als in Dollar
        if q.get("quoteType") == "CRYPTOCURRENCY" and symbol.endswith("-USD"):
            meta = hole_meta(symbol[:-4] + "-EUR")
            if meta:
                return meta
        meta = hole_meta(symbol)
        if meta:
            return meta
    return None


# ---------- Befehle ----------
def kopple(chat_id, code):
    if not (TELEGRAM_CODE and code and hmac.compare_digest(code.encode(), TELEGRAM_CODE.encode())):
        return False
    chats = melden.lade_chats(frisch=True)
    if chat_id not in chats:
        melden.speichere_chats(chats + [chat_id])
    return True


def cmd_liste():
    zeilen = lade_zeilen()
    if not zeilen:
        return "Noch keine Alarme. Schreib z.B. <b>Bitcoin unter 42000</b>."
    with ThreadPoolExecutor(max_workers=10) as pool:
        metas = list(pool.map(hole_meta, [z["symbol"] for z in zeilen]))
    teile = ["📋 <b>Deine Alarme</b>"]
    for z, m in zip(zeilen, metas):
        w = f" {waehrung(m['waehrung'])}" if m else ""
        grenzen = " · ".join(g for g in (
            f"unter {fmt(z['unter'])}{w}" if z["unter"] is not None else "",
            f"über {fmt(z['ueber'])}{w}" if z["ueber"] is not None else "") if g) or "keine Grenze"
        stand = f"aktuell {fmt(m['kurs'])}{w}" if m else "aktuell kein Kurs ⚠️"
        teile.append(f"\n<b>{html.escape(z['name'])}</b> ({html.escape(z['symbol'])})\n"
                     f"{grenzen}\n{stand}")
    return "\n".join(teile)


def cmd_setzen(name, art, grenze):
    art = "unter" if art.lower() in ("unter", "unterhalb", "<") else "ueber"
    if grenze <= 0:
        return "Die Grenze muss größer als 0 sein."
    zeilen = lade_zeilen()
    zeile = finde_zeile(zeilen, name)
    if zeile:
        meta = hole_meta(zeile["symbol"])
    else:
        meta = suche_symbol(name)
        if not meta:
            return (f"Zu „{html.escape(name)}“ habe ich nichts gefunden 🤔\n"
                    "Versuch den genauen Namen oder das Börsenkürzel, z.B. <b>SAP.DE unter 180</b>.")
        # Vielleicht gibt es das Symbol schon unter anderem Namen
        zeile = next((z for z in zeilen if z["symbol"].casefold() == meta["symbol"].casefold()), None)
        if not zeile:
            anzeige = name.strip()
            if anzeige.casefold() == meta["symbol"].casefold():
                anzeige = meta["name"]
            elif anzeige.islower():
                anzeige = anzeige.title()
            if meta["waehrung"] and meta["waehrung"] != "EUR":
                anzeige += f" ({meta['waehrung']})"
            zeile = {"symbol": meta["symbol"], "name": anzeige, "unter": None, "ueber": None}
            zeilen.append(zeile)

    andere = zeile["ueber"] if art == "unter" else zeile["unter"]
    if andere is not None and (grenze >= andere if art == "unter" else grenze <= andere):
        return (f"Das passt nicht zusammen: „unter“ muss kleiner sein als „über“ "
                f"(bisher {'über' if art == 'unter' else 'unter'} {fmt(andere)}).")
    alt = zeile[art]
    zeile[art] = grenze
    speichere_zeilen(zeilen)

    w = f" {waehrung(meta['waehrung'])}" if meta else ""
    wort = "unter" if art == "unter" else "über"
    text = (f"Alarm {'geändert' if alt is not None else 'gesetzt'} ✅\n"
            f"<b>{html.escape(zeile['name'])}</b> ({html.escape(zeile['symbol'])}) "
            f"{wort} {fmt(grenze)}{w}")
    if alt is not None:
        text += f"\n(vorher {wort} {fmt(alt)}{w})"
    if meta:
        text += f"\nAktuell: {fmt(meta['kurs'])}{w}"
        if (meta["kurs"] <= grenze) if art == "unter" else (meta["kurs"] >= grenze):
            text += f"\n⚠️ Der Kurs liegt schon {'darunter' if art == 'unter' else 'darüber'} – die Meldung kommt gleich."
    else:
        text += "\n⚠️ Gerade kommt kein Kurs – ich melde mich, sobald die Grenze erreicht ist."
    return text


def cmd_loeschen(name, art=None):
    zeilen = lade_zeilen()
    zeile = finde_zeile(zeilen, name)
    if not zeile:
        return f"Für „{html.escape(name)}“ gibt es keinen Alarm. Mit /liste siehst du alle."
    titel = f"<b>{html.escape(zeile['name'])}</b> ({html.escape(zeile['symbol'])})"
    if art:
        art = "unter" if art.lower() in ("unter", "unterhalb") else "ueber"
        wort = "unter" if art == "unter" else "über"
        if zeile[art] is None:
            return f"{titel} hat keine Grenze „{wort}“."
        zeile[art] = None
        if zeile["unter"] is None and zeile["ueber"] is None:
            zeilen.remove(zeile)
        speichere_zeilen(zeilen)
        return f"Gelöscht 🗑️\n{titel} – Grenze „{wort}“ entfernt."
    zeilen.remove(zeile)
    speichere_zeilen(zeilen)
    return f"Gelöscht 🗑️\n{titel}"


def cmd_kurs(name):
    zeile = finde_zeile(lade_zeilen(), name)
    meta = hole_meta(zeile["symbol"]) if zeile else suche_symbol(name)
    if not meta:
        return f"Zu „{html.escape(name)}“ bekomme ich gerade keinen Kurs."
    anzeige = zeile["name"] if zeile else meta["name"]
    return (f"<b>{html.escape(anzeige)}</b> ({html.escape(meta['symbol'])})\n"
            f"Aktuell: {fmt(meta['kurs'])} {waehrung(meta['waehrung'])}")


def antworte(text):
    """Versteht eine Nachricht und gibt die Antwort zurück."""
    text = " ".join(text.split())
    befehl = re.sub(r"@\w+", "", text.split(" ")[0]).lower() if text.startswith("/") else ""
    rest = text.split(" ", 1)[1].strip() if " " in text else ""

    if befehl in ("/start", "/hilfe", "/help") or text.lower() in ("hilfe", "help", "?"):
        return ("Hallo 👋 " if befehl == "/start" else "") + HILFE
    if befehl in ("/liste", "/list", "/alarme") or text.lower() in ("liste", "alarme", "list"):
        return cmd_liste()
    if befehl in ("/kurs", "/preis") and rest:
        return cmd_kurs(rest)
    if befehl in ("/loesche", "/loeschen", "/lösche", "/delete") and rest:
        text = "lösche " + rest
    elif befehl:
        text = rest or text  # z.B. "/alarm Bitcoin unter 42000"

    m = RE_LOESCHEN.match(text) or RE_LOESCHEN_HINTEN.match(text)
    if m:
        return cmd_loeschen(m["name"], m["art"])
    m = RE_SETZEN.match(text) or RE_SETZEN_ZEICHEN.match(text)
    if m:
        try:
            grenze = parse_zahl(m["zahl"], m["faktor"])
        except ValueError:
            return f"Die Zahl „{html.escape(m['zahl'])}“ verstehe ich nicht."
        return cmd_setzen(m["name"], m["art"], grenze)
    m = RE_KURS.match(text)
    if m:
        return cmd_kurs(m["name"])
    return "Das habe ich nicht verstanden 🤔\n\n" + HILFE


# ---------- Handler ----------
def lambda_handler(event, context):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    secret = headers.get("x-telegram-bot-api-secret-token", "")
    if not melden.TELEGRAM_TOKEN or not hmac.compare_digest(
            secret.encode(), melden.webhook_secret().encode()):
        return {"statusCode": 403, "body": "forbidden"}

    try:
        body = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body).decode("utf-8")
        msg = json.loads(body).get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        text = (msg.get("text") or "").strip()
        if chat_id is None or not text:
            return {"statusCode": 200, "body": "ok"}

        if text.startswith("/start") and len(text.split()) > 1 and kopple(chat_id, text.split()[1]):
            antwort = "Verbunden ✅ Ab jetzt kommen deine Preisalarme hier an.\n\n" + HILFE
        elif chat_id not in melden.lade_chats():
            antwort = "Dieser Bot ist privat 🔒 Bitte öffne den Einladungslink, den du bekommen hast."
        else:
            try:
                antwort = antworte(text)
            except Exception as e:
                print("Fehler beim Verarbeiten:", repr(e))
                antwort = "Da ist gerade etwas schiefgegangen 😕 Bitte versuch es gleich nochmal."
        melden.sende(chat_id, antwort)
    except Exception as e:
        print("Bot-Fehler:", repr(e))
    # Immer 200, sonst schickt Telegram dieselbe Nachricht immer wieder
    return {"statusCode": 200, "body": "ok"}
