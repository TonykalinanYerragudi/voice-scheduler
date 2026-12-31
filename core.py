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
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError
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
    due = table().query_entities(
        "PartitionKey eq @p and status eq 'scheduled' and due_at le @t",
        parameters={"p": PARTITION, "t": stamp(current)},
    )
    for entity in list(due):
        message_id = entity["RowKey"]
        if entity["due_at"] < stamp(current - timedelta(minutes=MAX_LATE_MINUTES)):
            entity["status"] = "missed"
            save(entity, entity.metadata["etag"])
            continue
        # The list may have changed since this message was scheduled.
        if not is_allowed(entity["to"]):
            logging.error("Not calling %s: number is not in ALLOWED_NUMBERS", message_id)
            entity["status"] = "failed"
            entity["error"] = "Not called: this number is not in ALLOWED_NUMBERS."
            save(entity, entity.metadata["etag"])
            continue
        # Claim before dialling: two workers can never both place this call.
        entity["status"] = "calling"
        entity["attempts"] += 1
        if not save(entity, entity.metadata["etag"]):
            continue
        update = {"PartitionKey": PARTITION, "RowKey": message_id}
        try:
            update["call_sid"] = call(message_id, entity["to"], entity["attempts"])
        except TwilioRestException as error:
            logging.error("Twilio rejected %s: %s", message_id, error.msg)
            update.update(status="failed", error=str(error.msg)[:500])
        except Exception:
            # The call may or may not have been placed, so never redial automatically.
            logging.exception("Unknown result for %s", message_id)
            update.update(status="unknown")
        table().update_entity(update, mode=UpdateMode.MERGE)


def record_result(message_id, attempt, call_status, duration):
    entity = table().get_entity(PARTITION, message_id)
    if entity["status"] not in ("calling", "unknown") or entity["attempts"] != attempt:
        return  # repeated or out-of-date callback
    if call_status == "completed":
        heard_all = duration >= entity["audio_seconds"]
        entity["status"] = "delivered" if heard_all else "partial"
        entity["call_seconds"] = duration
    elif call_status in ("busy", "no-answer") and attempt < MAX_ATTEMPTS:
        entity["status"] = "scheduled"
        entity["due_at"] = stamp(now() + timedelta(minutes=RETRY_MINUTES))
    else:
        entity["status"] = call_status
    save(entity, entity.metadata["etag"])
