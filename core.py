"""Scheduling, calling and retry logic."""
import hashlib
import hmac
import io
import logging
import os
import re
import uuid
import wave
from datetime import datetime, timedelta, timezone

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import TableClient, UpdateMode
from azure.storage.blob import ContainerClient
from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client
from twilio.twiml.voice_response import VoiceResponse

PARTITION = "msg"
WAIT_AFTER_SECONDS = 5
MAX_ATTEMPTS = 3
RETRY_MINUTES = 10
MAX_LATE_MINUTES = 60  # after an outage, don't place calls long past their time
MAX_AUDIO_BYTES = 5 * 1024 * 1024
MAX_AUDIO_SECONDS = 120
COUNTS = "count"  # table partition holding one call counter per day
INDIA = timezone(timedelta(hours=5, minutes=30))  # Asia/Kolkata has no daylight saving
STUCK_MINUTES = 30
KEEP_RECORDING_DAYS = 30
ALERT_STATUSES = ("failed", "unknown", "missed", "busy", "no-answer")
FINISHED = ALERT_STATUSES + ("delivered", "partial", "canceled", "cancelled")

# Their detailed logs include request addresses, which contain the Account SID.
logging.getLogger("twilio").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.INFO)


class BadRequest(ValueError):
    pass


def now():
    return datetime.now(timezone.utc)


def stamp(dt):
    """Fixed-width UTC text, so string comparison equals time comparison."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def table():
    name = os.environ.get("MESSAGES_TABLE") or "messages"
    client = TableClient.from_connection_string(os.environ["AzureWebJobsStorage"], name)
    try:
        client.create_table()
    except ResourceExistsError:
        pass
    return client


def blobs():
    name = os.environ.get("RECORDINGS_CONTAINER") or "recordings"
    client = ContainerClient.from_connection_string(os.environ["AzureWebJobsStorage"], name)
    try:
        client.create_container()
    except ResourceExistsError:
        pass
    return client


def audio_token(message_id):
    key = os.environ["TWILIO_AUTH_TOKEN"].encode()
    return hmac.new(key, f"audio:{message_id}".encode(), hashlib.sha256).hexdigest()


def twiml_token(message_id):
    """Different from the audio token, so neither one opens the other address."""
    key = os.environ["TWILIO_AUTH_TOKEN"].encode()
    return hmac.new(key, f"twiml:{message_id}".encode(), hashlib.sha256).hexdigest()


def is_allowed(number):
    allowed = [n.strip() for n in os.environ.get("ALLOWED_NUMBERS", "").split(",")]
    return bool(number) and number in allowed


def create_message(to, send_at, audio):
    to = re.sub(r"[\s-]", "", to or "")
    if not re.fullmatch(r"\+[1-9]\d{7,14}", to):
        raise BadRequest("Phone number must include the country code, like +919876543210.")
    if not is_allowed(to):
        raise BadRequest("This number is not in ALLOWED_NUMBERS.")
    try:
        due = datetime.fromisoformat((send_at or "").replace("Z", "+00:00"))
    except ValueError:
        raise BadRequest("send_at must be an ISO date and time.")
    if due.tzinfo is None:
        raise BadRequest("send_at must include a time zone, like +05:30.")
    if due <= now():
        raise BadRequest("Pick a time in the future.")
    if len(audio) > MAX_AUDIO_BYTES:
        raise BadRequest("The recording is too large.")
    try:
        with wave.open(io.BytesIO(audio)) as w:
            seconds = w.getnframes() / w.getframerate()
    except (wave.Error, EOFError, ZeroDivisionError):
        raise BadRequest("The recording must be a WAV file.")
    if not 0 < seconds <= MAX_AUDIO_SECONDS:
        raise BadRequest(f"The recording must be 1 to {MAX_AUDIO_SECONDS} seconds long.")

    message_id = uuid.uuid4().hex
    blobs().upload_blob(f"{message_id}.wav", audio)
    entity = {
        "PartitionKey": PARTITION, "RowKey": message_id, "to": to, "due_at": stamp(due),
        "status": "scheduled", "attempts": 0, "audio_seconds": float(seconds),
    }
    table().create_entity(entity)
    return entity


def save(entity, etag):
    """Write only if nobody changed the row since we read it."""
    try:
        table().update_entity(entity, mode=UpdateMode.MERGE, etag=etag,
                              match_condition=MatchConditions.IfNotModified)
        return True
    except ResourceModifiedError:
        return False


def alert(message_id, status, reason):
    """One log line per failed message. Hides phone numbers, tokens and account ids."""
    reason = re.sub(r"(AC)?[0-9a-fA-F]{32,}", "[hidden]", reason)
    reason = re.sub(r"\+?\d[\d\s()-]{6,}\d", "[number]", reason)
    logging.error("CALL_ALERT id=%s status=%s reason=%s", message_id, status, " ".join(reason.split()))


def finish(entity, status, reason):
    """Save a failure, then log it, unless another worker changed the row first."""
    entity.update(status=status, error=reason)
    if save(entity, entity.metadata["etag"]):
        alert(entity["RowKey"], status, reason)


def daily_limit():
    """The limit, or None if the setting is wrong."""
    text = os.environ.get("MAX_CALLS_PER_DAY", "").strip() or "10"
    return int(text) if text.isdecimal() else None


def take_call_slot(limit):
    """Count one call for today in India. False means the limit is already used up."""
    day = now().astimezone(INDIA).strftime("%Y-%m-%d")
    while True:
        try:
            row = table().get_entity(COUNTS, day)
        except ResourceNotFoundError:
            try:
                table().create_entity({"PartitionKey": COUNTS, "RowKey": day, "calls": 0})
            except ResourceExistsError:
                pass
            continue
        if row["calls"] >= limit:
            return False
        row["calls"] += 1
        if save(row, row.metadata["etag"]):
            return True
        # Another worker counted a call at the same moment, so read again.


def cancel_message(message_id):
    entity = table().get_entity(PARTITION, message_id)
    if entity["status"] != "scheduled":
        return False
    entity["status"] = "cancelled"
    return save(entity, entity.metadata["etag"])


def twiml(message_id):
    response = VoiceResponse()
    base = os.environ["PUBLIC_BASE_URL"].rstrip("/")
    response.play(f"{base}/api/audio/{message_id}?token={audio_token(message_id)}")
    response.pause(length=WAIT_AFTER_SECONDS)
    response.hangup()
    return str(response)


def place_call(message_id, to, attempt):
    base = os.environ["PUBLIC_BASE_URL"].rstrip("/")
    client = Client(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"])
    # Twilio trial accounts reject calls that set other options, such as twiml or timeout.
    return client.calls.create(
        to=to, from_=os.environ["TWILIO_FROM_NUMBER"],
        url=f"{base}/api/twiml/{message_id}?token={twiml_token(message_id)}",
        status_callback=f"{base}/api/call-status/{message_id}/{attempt}",
    ).sid


def dispatch_due(call=place_call):
    current = now()
    limit = daily_limit()
    if limit is None:
        alert("none", "wrong-setting",
              "MAX_CALLS_PER_DAY must be a whole number, 0 or more. No calls are being placed.")
    due = table().query_entities(
        "PartitionKey eq @p and status eq 'scheduled' and due_at le @t",
        parameters={"p": PARTITION, "t": stamp(current)},
    )
    for entity in list(due):
        message_id = entity["RowKey"]
        if entity["due_at"] < stamp(current - timedelta(minutes=MAX_LATE_MINUTES)):
            finish(entity, "missed", f"Not called: over {MAX_LATE_MINUTES} minutes late.")
            continue
        # The list may have changed since this message was scheduled.
        if not is_allowed(entity["to"]):
            finish(entity, "failed", "Not called: this number is not in ALLOWED_NUMBERS.")
            continue
        if limit is None:
            continue  # stays scheduled, so it can still go out if the setting is fixed in time
        # Claim before dialling: two workers can never both place this call.
        entity["status"] = "calling"
        entity["calling_at"] = stamp(now())
        entity["attempts"] += 1
        if not save(entity, entity.metadata["etag"]):
            continue
        update = {"PartitionKey": PARTITION, "RowKey": message_id}
        if not take_call_slot(limit):
            update.update(status="failed", attempts=entity["attempts"] - 1,
                          error=f"Not called: daily limit of {limit} calls reached.")
        else:
            try:
                update["call_sid"] = call(message_id, entity["to"], entity["attempts"])
            except TwilioRestException as error:
                update.update(status="failed", error=str(error.msg)[:500])
            except Exception as error:
                # The call may or may not have been placed, so never redial automatically.
                update.update(status="unknown", error=f"Unclear if the call was placed ({type(error).__name__}).")
        table().update_entity(update, mode=UpdateMode.MERGE)
        if "error" in update:
            alert(message_id, update["status"], update["error"])


def mark_stuck_calls():
    """Twilio never reported back. The call may have happened, so don't redial."""
    stuck = table().query_entities(
        "PartitionKey eq @p and status eq 'calling' and calling_at lt @t",
        parameters={"p": PARTITION, "t": stamp(now() - timedelta(minutes=STUCK_MINUTES))},
    )
    for entity in list(stuck):
        finish(entity, "unknown", f"No result from Twilio after {STUCK_MINUTES} minutes.")


def delete_old_recordings():
    """Delete old audio but keep the message row as history."""
    old = table().query_entities(
        "PartitionKey eq @p and due_at lt @t",
        parameters={"p": PARTITION, "t": stamp(now() - timedelta(days=KEEP_RECORDING_DAYS))},
    )
    for entity in list(old):
        if entity["status"] not in FINISHED or entity.get("audio_deleted"):
            continue
        try:
            blobs().delete_blob(f"{entity['RowKey']}.wav")
        except ResourceNotFoundError:
            pass  # already gone
        entity["audio_deleted"] = True
        save(entity, entity.metadata["etag"])


def record_result(message_id, attempt, call_status, duration):
    entity = table().get_entity(PARTITION, message_id)
    if entity["status"] not in ("calling", "unknown") or entity["attempts"] != attempt:
        return  # repeated or out-of-date callback
    late = entity["status"] == "unknown"  # already alerted, and must never be redialled
    if call_status == "completed":
        heard_all = duration >= entity["audio_seconds"]
        entity["status"] = "delivered" if heard_all else "partial"
        entity["call_seconds"] = duration
    elif call_status in ("busy", "no-answer") and attempt < MAX_ATTEMPTS and not late:
        entity["status"] = "scheduled"
        entity["due_at"] = stamp(now() + timedelta(minutes=RETRY_MINUTES))
    else:
        entity["status"] = call_status
    if save(entity, entity.metadata["etag"]) and not late and entity["status"] in ALERT_STATUSES:
        alert(message_id, entity["status"], f"Twilio reported {call_status} on attempt {attempt}.")
