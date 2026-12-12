"""
Gemeinsames Melden für alle Funktionen: Telegram, mit ntfy als Rückfall.

- Ist ein Telegram-Bot eingerichtet (TELEGRAM_TOKEN) und mindestens ein Chat
  gekoppelt (chats.json in S3), gehen alle Meldungen per Telegram raus.
- Sonst – oder wenn Telegram/S3 gerade nicht erreichbar ist – geht die Meldung
  wie bisher über ntfy.sh. So geht kein Alarm verloren.

Umgebungsvariablen:
  TELEGRAM_TOKEN  (optional) Bot-Token von @BotFather; leer = Telegram aus
  BUCKET          (optional) S3-Bucket mit chats.json
  CHATS_KEY       (optional) Standard: chats.json
  NTFY_TOPIC      (optional) ntfy-Topic für den Rückfall
"""

import hashlib
import html
import json
import os
import time
import urllib.request

import boto3

s3 = boto3.client("s3")

BUCKET = os.environ.get("BUCKET", "")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHATS_KEY = os.environ.get("CHATS_KEY", "chats.json")

_chats_cache = (0.0, [])
_webhook_ok = False


# ---------- Telegram ----------
def telegram(methode, **params):
    """Ruft die Telegram-Bot-API auf. Wirft bei Fehlern eine Exception."""
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{methode}",
        data=json.dumps(params).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.load(r).get("result")


def sende(chat_id, text):
    """Schickt einen (HTML-formatierten) Text an einen Chat."""
    return telegram("sendMessage", chat_id=chat_id, text=text,
                    parse_mode="HTML", disable_web_page_preview=True)


def webhook_secret():
    """Geheimnis, mit dem Telegram sich beim Bot ausweist (aus dem Token abgeleitet)."""
    return hashlib.sha256(("webhook:" + TELEGRAM_TOKEN).encode()).hexdigest()[:40]


def webhook_sicherstellen(url):
    """Trägt die Bot-Adresse bei Telegram ein (einmal pro Kaltstart, idempotent)."""
    global _webhook_ok
    if _webhook_ok or not (TELEGRAM_TOKEN and url):
        return
    try:
        telegram("setWebhook", url=url, secret_token=webhook_secret(),
                 allowed_updates=["message"])
        telegram("setMyCommands", commands=[
            {"command": "liste", "description": "Alle Alarme anzeigen"},
            {"command": "hilfe", "description": "Was kann ich schreiben?"},
        ])
        _webhook_ok = True
        print("Telegram-Webhook gesetzt")
    except Exception as e:
        print("Telegram-Webhook konnte nicht gesetzt werden:", e)


# ---------- Gekoppelte Chats ----------
def lade_chats(frisch=False):
    """Liste der Chat-IDs, die den Bot benutzen dürfen und Alarme bekommen."""
    global _chats_cache
    zeit, chats = _chats_cache
    if not frisch and time.time() - zeit < 30:
        return chats
    try:
        chats = json.loads(s3.get_object(Bucket=BUCKET, Key=CHATS_KEY)["Body"].read())
    except s3.exceptions.NoSuchKey:
        chats = []
    _chats_cache = (time.time(), chats)
    return chats


def speichere_chats(chats):
    global _chats_cache
    s3.put_object(Bucket=BUCKET, Key=CHATS_KEY,
                  Body=json.dumps(sorted(set(chats))).encode("utf-8"),
                  ContentType="application/json")
    _chats_cache = (time.time(), sorted(set(chats)))


# ---------- Push ----------
def ntfy(titel, text, tag, prio):
    if not NTFY_TOPIC:
        return
    # JSON-Variante von ntfy -> Umlaute im Titel funktionieren
    payload = {"topic": NTFY_TOPIC, "title": titel, "message": text,
               "priority": prio, "tags": [tag]}
    req = urllib.request.Request(
        "https://ntfy.sh/",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=8).read()
    except Exception as e:
        print("ntfy-Push fehlgeschlagen:", e)


def push(titel, text, tag="chart_with_upwards_trend", prio=4):
    """Meldung an alle gekoppelten Telegram-Chats; klappt das nicht, über ntfy."""
    angekommen = 0
    if TELEGRAM_TOKEN and BUCKET:
        try:
            chats = lade_chats()
        except Exception as e:
            print("Chats konnten nicht geladen werden:", e)
            chats = []
        nachricht = f"<b>{html.escape(titel)}</b>\n{html.escape(text)}"
        for chat_id in chats:
            try:
                sende(chat_id, nachricht)
                angekommen += 1
            except Exception as e:
                print(f"Telegram an {chat_id} fehlgeschlagen:", e)
    if not angekommen:
        ntfy(titel, text, tag, prio)
