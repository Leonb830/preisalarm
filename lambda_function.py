"""
Preisalarm als AWS Lambda.

- Wird per EventBridge-Zeitplan jede Minute aufgerufen (kein while-Loop)
- Liest alarme.csv aus S3 (Symbol;Name;unter;ueber) -> änderbar ohne neues Deployment
- Holt Kurse direkt über die Yahoo-Chart-Schnittstelle (nur Standardbibliothek,
  kein yfinance/pandas -> kein Lambda-Layer nötig)
- Merkt sich ausgelöste Alarme in S3 (state.json), weil Lambda zustandslos ist
- Push aufs Handy über Telegram (siehe melden.py / bot.py), Rückfall: ntfy.sh
- Blind-Alarm: kommt für eine Aktie X Läufe (= Minuten) hintereinander kein Kurs,
  gibt es eine Push-Nachricht; sobald wieder Kurse kommen, eine Entwarnung.
  Gezählt werden Läufe, nicht Uhrzeit -> die Nachtpause löst keinen Fehlalarm aus.

Umgebungsvariablen:
  BUCKET        S3-Bucket mit alarme.csv
  NTFY_TOPIC    eigener, schwer erratbarer Topic-Name (Rückfall ohne Telegram)
  TELEGRAM_TOKEN (optional) Bot-Token; dann kommen die Meldungen per Telegram
  BOT_URL       (optional) Adresse der Bot-Funktion, wird bei Telegram eingetragen
  CSV_KEY       (optional) Standard: alarme.csv
  STATE_KEY     (optional) Standard: state.json
  BLIND_MINUTEN (optional) Standard: 5
"""

import csv
import io
import json
import os
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import melden
from melden import push, s3  # boto3 ist in der Lambda-Python-Runtime schon enthalten

BUCKET = os.environ["BUCKET"]
BOT_URL = os.environ.get("BOT_URL", "")
CSV_KEY = os.environ.get("CSV_KEY", "alarme.csv")
STATE_KEY = os.environ.get("STATE_KEY", "state.json")
BLIND_MINUTEN = int(os.environ.get("BLIND_MINUTEN", "5"))

HEADERS = {"User-Agent": "Mozilla/5.0 (preisalarm-lambda)"}


# ---------- S3 ----------
def lade_alarme():
    body = s3.get_object(Bucket=BUCKET, Key=CSV_KEY)["Body"].read().decode("utf-8-sig")

    def zahl(x):
        x = (x or "").strip().replace(",", ".")
        return float(x) if x else None

    alarme = []
    for z in csv.DictReader(io.StringIO(body), delimiter=";"):
        if not (z.get("symbol") or "").strip():
            continue
        alarme.append({
            "symbol": z["symbol"].strip(),
            "name": (z.get("name") or z["symbol"]).strip(),
            "unter": zahl(z.get("unter")),
            "ueber": zahl(z.get("ueber")),
        })
    return alarme


def lade_state():
    """state.json: {"ausgeloest": [...], "fehler": {symbol: n}, "blind": [...]}"""
    leer = {"ausgeloest": [], "fehler": {}, "blind": []}
    try:
        daten = json.loads(s3.get_object(Bucket=BUCKET, Key=STATE_KEY)["Body"].read())
    except s3.exceptions.NoSuchKey:
        return leer
    if isinstance(daten, list):  # altes Format (nur ausgelöste Alarme)
        daten = {"ausgeloest": daten}
    return {**leer, **daten}


def speichere_state(state):
    s3.put_object(Bucket=BUCKET, Key=STATE_KEY,
                  Body=json.dumps(state, sort_keys=True).encode("utf-8"),
                  ContentType="application/json")


# ---------- Kurse ----------
def hole_kurs(symbol):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(symbol)}?interval=1m&range=1d")
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.load(r)
        meta = data["chart"]["result"][0]["meta"]
        return symbol, float(meta["regularMarketPrice"])
    except Exception as e:
        print(f"Kein Kurs für {symbol}: {e}")
        return symbol, None


def hole_kurse(symbole):
    with ThreadPoolExecutor(max_workers=10) as pool:
        return {s: k for s, k in pool.map(hole_kurs, symbole) if k is not None}


# ---------- Handler ----------
def lambda_handler(event, context):
    melden.webhook_sicherstellen(BOT_URL)
    alarme = lade_alarme()
    symbole = sorted({a["symbol"] for a in alarme})
    namen = {a["symbol"]: a["name"] for a in alarme}
    kurse = hole_kurse(symbole)

    voll = lade_state()
    vorher = json.dumps(voll, sort_keys=True)
    state = set(voll["ausgeloest"])
    fehler = {s: n for s, n in voll["fehler"].items() if s in namen}
    blind = set(voll["blind"]) & set(symbole)
    gemeldet = []

    # --- Blind-Erkennung pro Aktie ---
    for s in symbole:
        if s in kurse:
            fehler.pop(s, None)
            if s in blind:
                blind.discard(s)
                push(f"✅ {namen[s]} wieder sichtbar",
                     f"Für {namen[s]} ({s}) kommen wieder Kurse an: {kurse[s]:.2f}",
                     tag="white_check_mark", prio=3)
                gemeldet.append(f"{s}#wieder_da")
        else:
            fehler[s] = fehler.get(s, 0) + 1
            if fehler[s] >= BLIND_MINUTEN and s not in blind:
                blind.add(s)
                push(f"⚠️ Blind auf {namen[s]}",
                     f"Seit {fehler[s]} Minuten keine Kurse für {namen[s]} ({s}). "
                     f"Preisalarme für diese Aktie funktionieren gerade nicht.",
                     tag="warning", prio=5)
                gemeldet.append(f"{s}#blind")

    # --- Preisalarme ---
    # Der Schlüssel enthält die Grenze: wird sie geändert (CSV oder Telegram-Bot),
    # ist der Alarm sofort wieder scharf.
    gueltig = set()
    for a in alarme:
        kurs = kurse.get(a["symbol"])
        for art, grenze in (("unter", a["unter"]), ("ueber", a["ueber"])):
            if grenze is None:
                continue
            key = f"{a['symbol']}#{art}#{grenze!r}"
            gueltig.add(key)
            alt = f"{a['symbol']}#{art}"  # Format vor dem Telegram-Bot
            if alt in state:
                state.discard(alt)
                state.add(key)
            if kurs is None:
                continue
            getroffen = kurs <= grenze if art == "unter" else kurs >= grenze
            if getroffen and key not in state:
                state.add(key)
                pfeil = "↓" if art == "unter" else "↑"
                push(f"{pfeil} {a['name']}",
                     f"{a['name']} ({a['symbol']}) steht bei {kurs:.2f} – Grenze {grenze:.2f}")
                gemeldet.append(key)
            elif not getroffen and key in state:
                state.discard(key)  # wieder scharf schalten
    state &= gueltig  # gelöschte/geänderte Alarme vergessen

    neu = {"ausgeloest": sorted(state), "fehler": fehler, "blind": sorted(blind)}
    if json.dumps(neu, sort_keys=True) != vorher:
        speichere_state(neu)

    print(f"{len(kurse)}/{len(symbole)} Kurse geholt, blind: {sorted(blind)}, gemeldet: {gemeldet}")
    return {"kurse": len(kurse), "blind": sorted(blind), "gemeldet": gemeldet}
