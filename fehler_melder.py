"""
Leitet den CloudWatch-Alarm (Preisalarm-Funktion fällt aus) weiter:
per Telegram, und falls das nicht geht (z.B. S3 nicht erreichbar), über ntfy.
"""

import json

from melden import push


def handler(event, context):
    for record in event["Records"]:
        msg = json.loads(record["Sns"]["Message"])
        zustand = msg.get("NewStateValue")
        if zustand == "ALARM":
            push("🚨 Preisalarm ausgefallen",
                 "Die Preisalarm-Funktion schlägt seit mehreren Minuten fehl "
                 "(z.B. S3 nicht erreichbar). Es werden KEINE Alarme verschickt. "
                 "Details in CloudWatch Logs.",
                 tag="rotating_light", prio=5)
        elif zustand == "OK":
            push("✅ Preisalarm läuft wieder",
                 "Die Preisalarm-Funktion arbeitet wieder normal.",
                 tag="white_check_mark", prio=3)
