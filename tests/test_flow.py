"""Needs Azurite running. Twilio is faked, so no real calls are placed."""
import io, json, os, sys, uuid, wave
from datetime import timedelta
from pathlib import Path

# Unique names keep tests away from the real app's messages and recordings.
RUN = uuid.uuid4().hex[:12]
os.environ.update(MESSAGES_TABLE=f"testmessages{RUN}", RECORDINGS_CONTAINER=f"test-recordings-{RUN}")
os.environ.update(AzureWebJobsStorage="UseDevelopmentStorage=true", TWILIO_AUTH_TOKEN="secret",
                  ALLOWED_NUMBERS="+919876543210", PUBLIC_BASE_URL="https://x.test")
sys.path.insert(0, str(Path(__file__).parents[1]))
import azure.functions as func
import pytest
from azure.data.tables import UpdateMode
from twilio.base.exceptions import TwilioRestException
from twilio.http import HttpClient
from twilio.http.response import Response
from twilio.request_validator import RequestValidator
from twilio.rest import Client
import core, function_app

FN = {f.get_function_name(): f.get_user_function() for f in function_app.app.get_functions()}


def wav(seconds=3):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * seconds)
    return out.getvalue()


def row(i): return core.table().get_entity("msg", i)


def set_due(i, minutes):
    core.table().update_entity({"PartitionKey": "msg", "RowKey": i,
        "due_at": core.stamp(core.now() + timedelta(minutes=minutes))}, mode=UpdateMode.MERGE)


@pytest.fixture(scope="session", autouse=True)
def clean_up():
    yield
    table, container = core.table(), core.blobs()
    assert table.table_name.startswith("testmessages")
    assert container.container_name.startswith("test-recordings-")
    table.delete_table()
    container.delete_container()


@pytest.fixture
def msg():
    for e in list(core.table().list_entities()): core.table().delete_entity(e)
    i = core.create_message("+91 98765-43210", core.stamp(core.now() + timedelta(hours=1)), wav())["RowKey"]
    return i


def callback(i, attempt, status, duration=0, sign=True):
    path = f"/api/call-status/{i}/{attempt}"
    form = {"CallStatus": status, "CallDuration": str(duration)}
    sig = RequestValidator("secret").compute_signature("https://x.test" + path, form) if sign else "bad"
    body = f"CallStatus={status}&CallDuration={duration}".encode()
    return FN["call_status"](func.HttpRequest("POST", "http://localhost:7071" + path, body=body,
        headers={"X-Twilio-Signature": sig}, route_params={"id": i, "attempt": str(attempt)})).status_code


def test_calls_once_only_when_due(msg):
    calls = []
    fake = lambda *a: calls.append(a) or "CA1"
    core.dispatch_due(fake); assert calls == []
    set_due(msg, -1)
    core.dispatch_due(fake); core.dispatch_due(fake)
    assert calls == [(msg, "+919876543210", 1)]
    assert callback(msg, 1, "completed", 9, sign=False) == 403
    assert row(msg)["status"] == "calling"
    assert callback(msg, 1, "completed", 9) == 204
    assert row(msg)["status"] == "delivered"


def test_early_hangup(msg):
    set_due(msg, -1); core.dispatch_due(lambda *a: "CA1")
    callback(msg, 1, "completed", 1)
    assert row(msg)["status"] == "partial"


def test_retries_then_stops(msg):
    for n in (1, 2, 3):
        set_due(msg, -1); core.dispatch_due(lambda *a: "CA1")
        callback(msg, n, "no-answer"); callback(msg, n, "no-answer")
        assert row(msg)["status"] == ("scheduled" if n < 3 else "no-answer")
        assert row(msg)["attempts"] == n


def test_errors_never_redial(msg):
    def boom(*a): raise ConnectionError()
    set_due(msg, -1); core.dispatch_due(boom)
    assert row(msg)["status"] == "unknown"


def test_twilio_rejection(msg):
    def no(*a): raise TwilioRestException(400, "u", "unverified")
    set_due(msg, -1); core.dispatch_due(no)
    assert row(msg)["status"] == "failed"


def test_number_removed_from_allowed_list(msg, monkeypatch):
    set_due(msg, -1)
    monkeypatch.setenv("ALLOWED_NUMBERS", "+919999999999")
    calls = []
    core.dispatch_due(lambda *a: calls.append(a))
    assert calls == []
    assert row(msg)["status"] == "failed"
    assert row(msg)["attempts"] == 0
    assert "ALLOWED_NUMBERS" in row(msg)["error"]


def test_default_storage_names(monkeypatch):
    monkeypatch.delenv("MESSAGES_TABLE"); monkeypatch.delenv("RECORDINGS_CONTAINER")
    assert core.table().table_name == "messages"
    assert core.blobs().container_name == "recordings"


def test_cancel_and_missed(msg):
    set_due(msg, -90); core.dispatch_due(lambda *a: pytest.fail())
    assert row(msg)["status"] == "missed"
    assert core.cancel_message(msg) is False


def test_cancel(msg):
    assert core.cancel_message(msg)
    set_due(msg, -1); core.dispatch_due(lambda *a: pytest.fail())


def test_audio_and_twiml(msg):
    x = core.twiml(msg)
    assert x.index("<Play>") < x.index('<Pause length="5"') < x.index("<Hangup")
    def get(t): return FN["audio"](func.HttpRequest("GET", "/", body=b"", params={"token": t}, route_params={"id": msg}))
    assert get("nope").status_code == 403
    assert get(core.audio_token(msg)).get_body() == wav()


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_twiml_address_needs_its_own_token(method):
    def get(t): return FN["twiml"](func.HttpRequest(method, "/", body=b"", params={"token": t}, route_params={"id": "abc"}))
    ok = get(core.twiml_token("abc"))
    assert ok.status_code == 200 and ok.mimetype == "text/xml"
    assert ok.get_body().decode() == core.twiml("abc")
    for wrong in ("", "nope", core.audio_token("abc"), core.twiml_token("other")):
        assert get(wrong).status_code == 403


def test_sends_only_options_allowed_on_trial(monkeypatch):
    sent = []
    class FakeHttp(HttpClient):
        def __init__(self): pass
        def request(self, method, url, params=None, data=None, **kwargs):
            sent.append(data)
            return Response(201, json.dumps({"sid": "CA1"}))
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACtest")
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+15005550006")
    monkeypatch.setattr(core, "Client", lambda sid, token: Client(sid, token, http_client=FakeHttp()))
    assert core.place_call("abc", "+919876543210", 2) == "CA1"
    assert sent == [{
        "To": "+919876543210", "From": "+15005550006",
        "Url": f"https://x.test/api/twiml/abc?token={core.twiml_token('abc')}",
        "StatusCallback": "https://x.test/api/call-status/abc/2",
    }]


def test_http_create():
    due = core.stamp(core.now() + timedelta(hours=1))
    def post(to):
        b = b"".join(f'--B\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in (("to", to), ("send_at", due)))
        b += b'--B\r\nContent-Disposition: form-data; name="audio"; filename="m.wav"\r\nContent-Type: audio/wav\r\n\r\n' + wav() + b"\r\n--B--\r\n"
        return FN["create"](func.HttpRequest("POST", "/", body=b, headers={"Content-Type": "multipart/form-data; boundary=B"}))
    assert post("+919876543210").status_code == 201
    r = post("+919999999999")
    assert r.status_code == 400 and "ALLOWED" in json.loads(r.get_body())["error"]


@pytest.mark.parametrize("to,at,audio", [
    ("98765", "2099-01-01T00:00:00Z", wav()), ("+919876543210", "2099-01-01T00:00:00", wav()),
    ("+919876543210", "2020-01-01T00:00:00Z", wav()), ("+919876543210", "2099-01-01T00:00:00Z", b"junk")])
def test_rejects_bad_input(to, at, audio):
    with pytest.raises(core.BadRequest): core.create_message(to, at, audio)
