"""
Lokaler Test ohne AWS und ohne Telegram:  python3 test_bot.py
S3, Telegram und Yahoo werden durch Attrappen ersetzt.
"""

import json
import os
import sys
import types


# ---------- Attrappen ----------
class NoSuchKey(Exception):
    pass


class FakeS3:
    exceptions = types.SimpleNamespace(NoSuchKey=NoSuchKey)

    def __init__(self):
        self.daten = {}

    def get_object(self, Bucket, Key):
        if Key not in self.daten:
            raise NoSuchKey(Key)
        import io
        return {"Body": io.BytesIO(self.daten[Key])}

    def put_object(self, Bucket, Key, Body, **_):
        self.daten[Key] = Body


fake_s3 = FakeS3()
sys.modules["boto3"] = types.SimpleNamespace(client=lambda name: fake_s3)
os.environ.update(BUCKET="test", NTFY_TOPIC="test-topic", TELEGRAM_TOKEN="123:TEST",
                  TELEGRAM_CODE="geheim123", BOT_URL="https://example.invalid/")

import bot  # noqa: E402
import lambda_function  # noqa: E402
import melden  # noqa: E402

gesendet = []   # (chat_id, text) über Telegram
ntfy_log = []   # Rückfall
api_log = []


def fake_telegram(methode, **p):
    api_log.append(methode)
    if methode == "sendMessage":
        gesendet.append((p["chat_id"], p["text"]))
    return True


melden.telegram = fake_telegram
melden.ntfy = lambda titel, text, tag, prio: ntfy_log.append(titel)

KURSE = {"BTC-EUR": 39500.0, "SAP.DE": 200.0, "AAPL": 330.0, "RHM.DE": 1500.0, "ALV.DE": 350.0}
WAEHRUNG = {"AAPL": "USD"}


def fake_meta(symbol):
    if symbol not in KURSE:
        return None
    return {"symbol": symbol, "kurs": KURSE[symbol],
            "waehrung": WAEHRUNG.get(symbol, "EUR"), "name": symbol + " AG"}


SUCHE = {"bitcoin": "BTC-EUR", "rheinmetall": "RHM.DE", "allianz": "ALV.DE"}
bot.hole_meta = fake_meta
bot.suche_symbol = lambda text: fake_meta(SUCHE.get(text.lower(), text.upper()))
lambda_function.hole_kurse = lambda symbole: {s: KURSE[s] for s in symbole if s in KURSE}


def schreibe(text, chat=42, secret=None):
    gesendet.clear()
    event = {"headers": {"X-Telegram-Bot-Api-Secret-Token":
                         melden.webhook_secret() if secret is None else secret},
             "body": json.dumps({"message": {"chat": {"id": chat}, "text": text}})}
    antwort = bot.lambda_handler(event, None)
    return antwort["statusCode"], (gesendet[-1][1] if gesendet else None)


def csv():
    return fake_s3.daten["alarme.csv"].decode()


def pruefe(bedingung, was):
    print(("  ok   " if bedingung else "  FEHLER ") + was)
    if not bedingung:
        raise SystemExit(1)


# ---------- Tests ----------
print("Zahlen")
for text, soll in [("42000", 42000), ("42.000", 42000), ("42.000,50", 42000.5), ("42,5", 42.5),
                   ("0.5", 0.5), ("1'000", 1000), ("180.25", 180.25), ("1.234.567", 1234567)]:
    pruefe(bot.parse_zahl(text) == soll, f"{text} -> {soll}")
pruefe(bot.parse_zahl("42", "k") == 42000, "42k -> 42000")
pruefe(bot.fmt(42000) == "42.000" and bot.fmt(1234.5) == "1.234,50" and bot.fmt(0.000123) == "0,000123",
       f"Anzeige: {bot.fmt(42000)}, {bot.fmt(1234.5)}, {bot.fmt(0.000123)}")

print("Sicherheit")
status, antwort = schreibe("/liste", secret="falsch")
pruefe(status == 403 and antwort is None, "falscher Header -> 403, keine Antwort")
status, antwort = schreibe("Bitcoin unter 42000")
pruefe("privat" in antwort and "alarme.csv" not in fake_s3.daten, "fremder Chat darf nichts")
status, antwort = schreibe("/start falscher-code")
pruefe("privat" in antwort, "falscher Code koppelt nicht")
status, antwort = schreibe("/start geheim123")
pruefe("Verbunden" in antwort and json.loads(fake_s3.daten["chats.json"]) == [42], "richtiger Code koppelt")

print("Alarme setzen")
fake_s3.daten["alarme.csv"] = ("symbol;name;unter;ueber\nSAP.DE;SAP;180;260\n"
                               "AAPL;Apple (USD);320;\n").encode()
status, antwort = schreibe("Bitcoin unter 42000")
print("      |", antwort.replace("\n", "\n      | "))
pruefe("Alarm gesetzt ✅" in antwort and "BTC-EUR;Bitcoin;42000;" in csv(), "Bitcoin unter 42000 (neu, per Suche)")
pruefe("schon darunter" in antwort, "Hinweis: Kurs liegt schon darunter")
status, antwort = schreibe("bitcoin über 50.000 €")
pruefe("BTC-EUR;Bitcoin;42000;50000" in csv(), "zweite Grenze an derselben Zeile")
status, antwort = schreibe("apple unter 300")
pruefe("geändert" in antwort and "AAPL;Apple (USD);300;" in csv() and "$" in antwort, "vorhandenen Alarm ändern (Apple)")
status, antwort = schreibe("SAP > 250")
pruefe("SAP.DE;SAP;180;250" in csv(), "Schreibweise mit >")
status, antwort = schreibe("SAP unter 300")
pruefe("passt nicht" in antwort and "SAP.DE;SAP;180;250" in csv(), "unter >= über wird abgelehnt")
status, antwort = schreibe("/alarm Rheinmetall ueber 2k")
pruefe("RHM.DE;Rheinmetall;;2000" in csv(), "/alarm ... ueber 2k")
status, antwort = schreibe("Quatschfirma unter 5")
pruefe("nichts gefunden" in antwort, "unbekannter Name")

print("Liste, Kurs, Löschen")
status, antwort = schreibe("/liste")
print("      |", antwort.replace("\n", "\n      | "))
pruefe(all(n in antwort for n in ("SAP", "Apple", "Bitcoin", "Rheinmetall")), "/liste zeigt alle")
status, antwort = schreibe("Kurs Bitcoin")
pruefe("39.500" in antwort, "Kurs Bitcoin")
status, antwort = schreibe("lösche Bitcoin unter")
pruefe("BTC-EUR;Bitcoin;;50000" in csv(), "nur eine Grenze löschen")
status, antwort = schreibe("/loesche bitcoin")
pruefe("BTC-EUR" not in csv() and "Gelöscht" in antwort, "ganzen Alarm löschen")
status, antwort = schreibe("lösche Bitcoin")
pruefe("keinen Alarm" in antwort, "Löschen ohne Alarm")
status, antwort = schreibe("was geht")
pruefe("nicht verstanden" in antwort, "Unverständliches -> Hilfe")

print("Preisalarm kommt per Telegram")
schreibe("Bitcoin unter 42000")
gesendet.clear()
ergebnis = lambda_function.lambda_handler({}, None)
pruefe("setWebhook" in api_log, "Webhook wird automatisch eingetragen")
pruefe(any("Bitcoin" in t and "39500.00" in t for _, t in gesendet) and not ntfy_log,
       f"Meldung an Telegram, nicht ntfy: {ergebnis['gemeldet']}")
gesendet.clear()
lambda_function.lambda_handler({}, None)
pruefe(not gesendet, "keine doppelte Meldung")
schreibe("Bitcoin unter 41000")
gesendet.clear()
lambda_function.lambda_handler({}, None)
pruefe(len(gesendet) == 1, "geänderte Grenze ist sofort wieder scharf")
schreibe("lösche Bitcoin")
lambda_function.lambda_handler({}, None)
pruefe(not any("BTC" in k for k in json.loads(fake_s3.daten["state.json"])["ausgeloest"]),
       "gelöschter Alarm wird vergessen")

print("Altes state.json-Format")
fake_s3.daten["alarme.csv"] = b"symbol;name;unter;ueber\nSAP.DE;SAP;210;\n"
fake_s3.daten["state.json"] = json.dumps({"ausgeloest": ["SAP.DE#unter"]}).encode()
gesendet.clear()
lambda_function.lambda_handler({}, None)
pruefe(not gesendet, "bereits gemeldeter Alarm wird nach dem Update nicht nochmal gemeldet")

print("Rückfall auf ntfy")
melden.telegram = lambda *a, **k: (_ for _ in ()).throw(OSError("Telegram weg"))
fake_s3.daten["alarme.csv"] = b"symbol;name;unter;ueber\nSAP.DE;SAP;;190\n"
lambda_function.lambda_handler({}, None)
pruefe(len(ntfy_log) == 1, "Telegram nicht erreichbar -> ntfy")

print("\nAlles in Ordnung ✅")
