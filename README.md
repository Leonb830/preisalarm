# Preisalarm

Serverless price alerts for stocks, ETFs, indices and crypto, running on AWS Lambda and controlled through a Telegram bot.

I built this because my broker app only allows a handful of free price alerts. This runs every minute, has no limit on the number of alerts, and can be used by someone who has never seen a terminal: you just text the bot.

```
You:  Bitcoin unter 42000
Bot:  Alarm gesetzt ✅
      Bitcoin (BTC-EUR) unter 42.000 €
      Aktuell: 43.150 €
```

> The bot's messages and the code comments are in German. The bot understands plain German phrases like `SAP über 260`, `Kurs Bitcoin` or `lösche Bitcoin`.

## Features

- **Checks every minute**, around the clock (EventBridge schedule, no always-on server)
- **One alert per instrument and direction**: "below X" and/or "above Y"
- **Telegram bot** to add, change, list and delete alerts in plain language
- **Finds the ticker for you**: write "Rheinmetall" and it resolves to `RHM.DE`, preferring the Xetra listing in euros and crypto in EUR
- **No duplicate alerts**: an alert fires once and re-arms when the price moves back or the limit changes
- **Blind detection**: if no price arrives for an instrument for several runs, you get a warning, and an all-clear when prices return
- **Failure alarm**: a CloudWatch alarm notifies you if the function itself fails for several minutes
- **Fallback channel**: if Telegram or S3 is unreachable, messages go out via [ntfy.sh](https://ntfy.sh)
- **Private by default**: only chats paired with an invite code can use the bot; requests without Telegram's secret header get a 403
- **Standard library only** (plus `boto3`, which Lambda already ships): no layers, no dependencies to install

## How it works

```
EventBridge (every minute)
        │
        ▼
 PreisalarmFunction ──► price API ──► compare with limits ──► Telegram / ntfy
        │  ▲
        ▼  │
   S3 bucket: alarme.csv (alerts), state.json (fired alerts), chats.json (paired chats)
        ▲
        │
   BotFunction  ◄── Telegram webhook (Lambda Function URL)

 CloudWatch alarm ──► SNS ──► FehlerMelderFunction ──► Telegram / ntfy
```

| File | Purpose |
| --- | --- |
| `lambda_function.py` | Runs every minute: loads alerts, fetches prices, sends notifications |
| `bot.py` | Telegram bot: parses messages and edits `alarme.csv` in S3 |
| `melden.py` | Shared notification code: Telegram with ntfy fallback |
| `fehler_melder.py` | Forwards the CloudWatch failure alarm |
| `template.yaml` | AWS SAM template for the whole stack |
| `test_bot.py` | Local tests with fakes for S3, Telegram and the price API |

## Setup

You need an AWS account, the [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html) and a Telegram bot token from [@BotFather](https://t.me/BotFather).

1. Copy the example config and fill in your own values:

   ```bash
   cp samconfig.example.toml samconfig.toml
   ```

   - `NtfyTopic`: a long, hard-to-guess topic name (fallback channel)
   - `TelegramToken`: the bot token from @BotFather
   - `TelegramCode`: any secret string, used once to pair your chat

2. Build and deploy:

   ```bash
   sam build
   sam deploy
   ```

3. Pair your chat by sending the bot `/start <your TelegramCode>`.

4. Add alerts by texting the bot, or upload a CSV to the bucket from the stack outputs (see `alarme.example.csv`):

   ```csv
   symbol;name;unter;ueber
   SAP.DE;SAP;180;260
   BTC-EUR;Bitcoin;40000;
   ```

`samconfig.toml` and `alarme.csv` are git-ignored so that tokens and your personal watchlist never end up in the repository.

## Bot commands

| You write | What happens |
| --- | --- |
| `Bitcoin unter 42000` | Alert when the price falls below 42,000 |
| `SAP über 260` or `SAP > 260` | Alert when the price rises above 260 |
| `/liste` | All alerts with the current price |
| `Kurs Bitcoin` | Current price |
| `lösche Bitcoin` | Remove the alert (`lösche Bitcoin unter` removes only that limit) |
| `/hilfe` | Help |

Numbers can be written the German way: `42.000`, `42.000,50`, `42k`.

## Tests

No AWS account or network needed:

```bash
python3 test_bot.py
```

## Notes

- Prices come from an unofficial Yahoo Finance endpoint. It can change or stop working at any time and is meant for personal use only. Check the provider's terms before using this for anything else.
- This tool only reports prices against limits you set yourself. It is not investment advice.
- Running it costs very little at this size, but it is not free: you pay AWS for Lambda invocations, S3 requests and the CloudWatch alarm.
