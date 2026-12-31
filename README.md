# Voice message scheduler (proof of concept)

Records a message, calls a number at the chosen time, plays the recording,
waits 5 seconds and hangs up. Busy or unanswered calls are retried: 3 attempts
in total, 10 minutes apart.

Azure Functions (Python) · Table Storage (jobs) · Blob Storage (audio) · Twilio (calls)

## Run it locally

You need Python 3.11 or 3.12, Azure Functions Core Tools v4, Node.js (for
Azurite) and a tunnel tool such as ngrok.

1. Create a Twilio account, get a voice-capable number and verify your own mobile
   number. In Twilio's voice geographic permissions, allow calls to India.
2. Copy `local.settings.example.json` to `local.settings.json` and fill it in.
   `ALLOWED_NUMBERS` is a comma-separated list; no other number can be called.
3. Install and start storage:

       python -m venv .venv
       source .venv/bin/activate      # Windows: .venv\Scripts\activate
       pip install -r requirements.txt
       npx azurite --location .azurite --skipApiVersionCheck

4. In a second terminal, run `ngrok http 7071`. Put its https address in
   `PUBLIC_BASE_URL`. Twilio uses it to fetch the audio and report results.
5. In a third terminal, activate the venv and run `func start`.
6. Open http://localhost:7071/api/app

Due calls are checked once a minute, so a call can start up to a minute late.

## Statuses

| Status | Meaning |
|---|---|
| scheduled | Waiting, or waiting to retry |
| calling | Call placed, result pending |
| delivered | Call lasted at least as long as the recording |
| partial | They hung up early |
| busy / no-answer | All 3 attempts used |
| failed | Twilio rejected the call or could not connect it, or the number is no longer in `ALLOWED_NUMBERS` |
| canceled | Twilio cancelled the call |
| cancelled | You cancelled it before it was due |
| missed | The system was down for over an hour past the due time |
| unknown | Result unclear; not redialled, to avoid a duplicate call |

## Deploying

Set the same settings on the Function App, with `PUBLIC_BASE_URL` as its own
https address. Open the page as `/api/app?code=<function key>`. That key gives
full access to the API, so this suits a demo, not public users.

## Before real users

- Sign-in, recipient consent and opt-out, daily limits
- Voicemail detection (voicemail currently counts as answered)
- An India-licensed calling provider and a check of TRAI rules

## Tests

With Azurite running: `pip install pytest && pytest`. No real calls are placed.
Tests use their own temporary table and blob container and delete them afterwards.
The app's own names default to `messages` and `recordings`; override them with
`MESSAGES_TABLE` and `RECORDINGS_CONTAINER`.
