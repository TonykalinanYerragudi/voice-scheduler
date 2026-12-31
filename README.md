# Voice message scheduler

Record a message in your browser, pick a phone number and a time, and the app calls
that number, plays your recording, waits 5 seconds and hangs up. If the line is busy
or nobody answers, it tries again: 3 attempts in total, 10 minutes apart.

<img src="docs/screenshot.png" width="420" alt="The app's page: a Start recording button, a phone number box, a date and time box, and a Schedule call button">

> **Call only people who have agreed to receive your calls.** Automated calls are
> regulated in many countries. You are responsible for following the rules where you
> and the people you call live.

**Status:** a small proof of concept for one user. It has been tested locally with a
Twilio trial account. The Azure sign-in setup has automated tests but has not yet been
tried on a live deployment.

## How it works

```mermaid
flowchart LR
    You["Your browser"] -->|"1. recording, number, time"| App["Azure Functions app (Python)"]
    App <-->|"2. save and read"| Storage["Azure Storage: messages and recordings"]
    Timer["Timer, every minute"] -->|"3. find due calls"| App
    App -->|"4. start call"| Twilio["Twilio"]
    Twilio -->|"5. fetch instructions and audio, report result"| App
    Twilio -->|"6. phone call"| Phone["Recipient"]
```

The app doesn't stay connected during a call. It asks Twilio to start one, then Twilio
contacts the app, so the app needs a public https address.

| File | Purpose |
|---|---|
| `page.html` | The page: records audio and converts it to WAV |
| `function_app.py` | Web addresses, access checks and timers |
| `core.py` | Scheduling, calling, retries, limits and cleanup |
| `tests/test_flow.py` | Tests, using a fake Twilio |

## Run it locally

You need:

- Python 3.11 or 3.12
- Node.js
- Azure Functions Core Tools v4: `npm install -g azure-functions-core-tools@4`
- A [Twilio](https://www.twilio.com) account; a trial account is enough
- A tunnel that gives port 7071 a public https address, such as ngrok or VS Code port
  forwarding

### 1. Set up Twilio

Verify your own mobile number in Twilio, and note your Account SID, Auth Token and
Twilio phone number. On a trial, the **Try out Voice** page shows the number to call
from. On a paid account, also allow calls to your country in the voice geographic
permissions.

### 2. Install

    python3.12 -m venv .venv
    source .venv/bin/activate      # Windows: .venv\Scripts\activate
    pip install -r requirements.txt
    cp local.settings.example.json local.settings.json

If `cryptography` fails to build, add `--only-binary=:all:` to the `pip install` command.

### 3. Fill in `local.settings.json`

This file holds your secrets. Git ignores it; never commit it.

| Setting | Value |
|---|---|
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | From your Twilio account |
| `TWILIO_FROM_NUMBER` | Your Twilio number, with country code and no spaces |
| `ALLOWED_NUMBERS` | Numbers the app may call, separated by commas. It refuses all others |
| `MAX_CALLS_PER_DAY` | Limit for the whole app per calendar day in India. Default 10; 0 stops all calls |
| `PUBLIC_BASE_URL` | Your tunnel's https address, with no slash at the end |
| `LOCAL_DEV` | `1` to skip Microsoft sign-in on your computer |
| `ALLOWED_USER_ID` | Leave blank locally; used only in Azure |

### 4. Start it

Use three terminals:

    npx azurite --location .azurite --skipApiVersionCheck    # local storage
    ngrok http 7071                                          # or your own tunnel
    func start                                               # the app, with .venv active

Open http://localhost:7071/api/app, record a message and schedule it. Calls are checked
once a minute, so one can start up to a minute late.

With `LOCAL_DEV` on, the page works only at `localhost`. The tunnel is just for Twilio.
If it needs a public setting, as VS Code does, turn that off when you finish.

## Costs

- **Twilio** charges for calls, and for a phone number on a paid account. See its
  [voice pricing](https://www.twilio.com/en-us/voice/pricing) for your country. Each
  retry is a separate call.
- **Trial accounts** can call only verified numbers in your sign-up country, and are
  limited to 30 days or 75 voice minutes. See
  [Twilio's trial limits](https://www.twilio.com/docs/usage/trials).
- **Azure** may charge for Functions, storage and logs. Running locally costs nothing
  in Azure.
- `MAX_CALLS_PER_DAY` limits the number of calls, not the amount you spend. Set usage
  alerts in Twilio and a budget in Azure too.

## Security

- **Who can be called:** only `ALLOWED_NUMBERS`, checked when scheduling and again just
  before dialling.
- **Who can use the page:** in Azure, only the Microsoft account in `ALLOWED_USER_ID`.
  If that setting is missing or sign-in is switched off, everyone is refused.
- **Twilio's addresses** (`audio`, `twiml`, `call-status`) are public but need a secret
  token or a valid Twilio signature.
- **No duplicate calls:** a message is claimed before dialling. If the result is
  unclear, it is never redialled.
- **Personal data:** phone numbers stay in the message history until you delete them.
  Recordings are deleted 30 days after the call was due.
- **If your Auth Token leaks,** replace it in Twilio straight away.

## Deploy to Azure

Set the same settings on the Function App, except `LOCAL_DEV`, with `PUBLIC_BASE_URL`
as its own https address. Then set up sign-in:

1. In the Function App, open **Settings > Authentication** and add Microsoft as the
   identity provider, for the current tenant only.
2. Choose **Allow unauthenticated access**. Twilio can't sign in, so the app does the
   checks itself.
3. Copy your Object ID from your user page in Microsoft Entra ID, and save it as the
   `ALLOWED_USER_ID` app setting.
4. Open `/api/app`. It sends you to Microsoft to sign in, then back to the page.
5. Check that a private window can't open the page without signing in, and that another
   account gets a 403.

| Request | Result |
|---|---|
| Not signed in | Page redirects to sign-in; messages API returns 401 |
| Signed in as someone else | 403 |
| `ALLOWED_USER_ID` missing, or Authentication switched off | 403 for everyone |
| POST or DELETE whose `Origin` is missing or another site | 403 |

`LOCAL_DEV` is ignored in Azure.

## Message statuses

| Status | Meaning |
|---|---|
| scheduled | Waiting, or waiting to retry |
| calling | Call placed, result pending |
| delivered | Call lasted at least as long as the recording |
| partial | They hung up early |
| busy / no-answer | All 3 attempts used, or reported late on an `unknown` call |
| failed | Twilio rejected the call or could not connect it, the number is no longer in `ALLOWED_NUMBERS`, or the daily limit was reached |
| canceled | Twilio cancelled the call |
| cancelled | You cancelled it before it was due |
| missed | The system was down for over an hour past the due time |
| unknown | Result unclear, or no result after 30 minutes; never redialled |

## Alerts and cleanup

When a message ends as failed, unknown, missed, busy or no-answer, the app writes one
error log, with phone numbers and tokens hidden:

    CALL_ALERT id=<message id> status=<status> reason=<reason>

- A busy or unanswered call that will be retried is not logged.
- If Twilio reports back late on an `unknown` message, its status is corrected without
  a second alert.
- If `MAX_CALLS_PER_DAY` is not a whole number of 0 or more, no calls are placed and
  `CALL_ALERT id=none status=wrong-setting` is logged every minute until it is fixed.
  Waiting messages stay scheduled, but are marked missed once over an hour late.

Old recordings are deleted once a day at 20:30 UTC (2:00 AM in India). When run locally,
the timer uses your computer's time zone. The message history is kept.

## Tests

With Azurite running:

    pip install pytest
    pytest

No real calls are placed. Tests use their own temporary table and blob container and
delete them afterwards. The app's own names default to `messages` and `recordings`;
override them with `MESSAGES_TABLE` and `RECORDINGS_CONTAINER`.

## Not included yet

- Sign-in for more than one user
- Recording consent and letting people opt out
- Voicemail detection: voicemail currently counts as answered
- For real use in India: a licensed calling provider and a check of TRAI rules
