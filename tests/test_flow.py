"""Needs Azurite running. Twilio is faked, so no real calls are placed."""
import io, json, logging, os, sys, uuid, wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

# Unique names keep tests away from the real app's messages and recordings.
RUN = uuid.uuid4().hex[:12]
os.environ.update(MESSAGES_TABLE=f"testmessages{RUN}", RECORDINGS_CONTAINER=f"test-recordings-{RUN}")
os.environ.update(AzureWebJobsStorage="UseDevelopmentStorage=true", TWILIO_AUTH_TOKEN="secret",
                  ALLOWED_NUMBERS="+919876543210", PUBLIC_BASE_URL="https://x.test")
sys.path.insert(0, str(Path(__file__).parents[1]))
import azure.functions as func
import pytest
import requests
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


def new_message():
    return core.create_message("+919876543210", core.stamp(core.now() + timedelta(hours=1)), wav())["RowKey"]


def change(i, **values):
    core.table().update_entity({"PartitionKey": "msg", "RowKey": i, **values}, mode=UpdateMode.MERGE)


def alerts(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("CALL_ALERT")]


def reject(*a): raise TwilioRestException(400, "u", "The number +91 98765-43210 is bad, token " + "ab" * 32)


def test_daily_limit_counts_retries(msg, monkeypatch, caplog):
    monkeypatch.setenv("MAX_CALLS_PER_DAY", "2")
    calls = []
    fake = lambda *a: calls.append(a) or "CA1"
    for n in (1, 2):
        set_due(msg, -1); core.dispatch_due(fake); callback(msg, n, "busy")
    assert alerts(caplog) == []
    set_due(msg, -1); core.dispatch_due(fake)
    assert len(calls) == 2
    assert row(msg)["status"] == "failed" and row(msg)["attempts"] == 2
    assert "daily limit of 2" in row(msg)["error"]
    assert len(alerts(caplog)) == 1


def test_rejected_calls_count_towards_limit(msg, monkeypatch):
    monkeypatch.setenv("MAX_CALLS_PER_DAY", "1")
    set_due(msg, -1); core.dispatch_due(reject)
    second = new_message()
    set_due(second, -1); core.dispatch_due(lambda *a: pytest.fail())
    assert "daily limit" in row(second)["error"]


def test_limit_resets_at_midnight_in_india(msg, monkeypatch):
    at = lambda text: monkeypatch.setattr(core, "now", lambda: datetime.fromisoformat(text))
    at("2030-01-01T18:29:59+00:00")
    assert core.take_call_slot(1) and not core.take_call_slot(1)
    at("2030-01-01T18:30:00+00:00")
    assert core.take_call_slot(1)


def test_limit_holds_with_many_workers(msg):
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(lambda _: core.take_call_slot(3), range(8))) == 3


def test_limit_setting(msg, monkeypatch):
    monkeypatch.delenv("MAX_CALLS_PER_DAY", raising=False); assert core.daily_limit() == 10
    monkeypatch.setenv("MAX_CALLS_PER_DAY", " "); assert core.daily_limit() == 10
    monkeypatch.setenv("MAX_CALLS_PER_DAY", "0"); set_due(msg, -1)
    core.dispatch_due(lambda *a: pytest.fail())
    assert row(msg)["status"] == "failed"


@pytest.mark.parametrize("wrong", ["ten", "-1", "2.5", "1e3"])
def test_wrong_limit_setting_alerts_and_places_no_calls(msg, monkeypatch, caplog, wrong):
    monkeypatch.setenv("MAX_CALLS_PER_DAY", wrong)
    set_due(msg, -1); core.dispatch_due(lambda *a: pytest.fail())
    assert row(msg)["status"] == "scheduled" and row(msg)["attempts"] == 0
    [line] = alerts(caplog)
    assert "status=wrong-setting" in line and "MAX_CALLS_PER_DAY" in line
    set_due(msg, -90); core.dispatch_due(lambda *a: pytest.fail())
    assert row(msg)["status"] == "missed"
    second = new_message(); set_due(second, -1)
    monkeypatch.setenv("MAX_CALLS_PER_DAY", "5"); core.dispatch_due(lambda *a: "CA1")
    assert row(second)["status"] == "calling"


def test_twilio_library_does_not_log_private_values(monkeypatch, caplog):
    def answer(session, request, **kwargs):
        r = requests.Response(); r.status_code = 201; r._content = b'{"sid": "CA1"}'
        return r
    monkeypatch.setattr(requests.Session, "send", answer)
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACprivate")
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+15005550006")
    caplog.set_level(logging.DEBUG)
    assert core.place_call("abc", "+919876543210", 1) == "CA1"
    for private in ("ACprivate", "api.twilio.com", "9876543210", "5005550006", "token="):
        assert private not in caplog.text
    logging.getLogger("twilio.http_client").error("real problem")
    assert "real problem" in caplog.text
    # Prove this test would notice: with the library's own logging on, the address appears.
    with caplog.at_level(logging.INFO, logger="twilio"):
        core.place_call("abc", "+919876543210", 1)
    assert "ACprivate" in caplog.text


def test_alert_hides_private_values(msg, caplog):
    set_due(msg, -1); core.dispatch_due(reject)
    [line] = alerts(caplog)
    assert line.startswith(f"CALL_ALERT id={msg} status=failed reason=The number [number] is bad")
    assert "43210" not in caplog.text and "abab" not in line
    assert [r.levelno for r in caplog.records if "CALL_ALERT" in r.getMessage()] == [logging.ERROR]


@pytest.mark.parametrize("status", ["busy", "no-answer", "failed"])
def test_one_alert_after_last_attempt(msg, caplog, status):
    change(msg, status="calling", attempts=3)
    callback(msg, 3, status); callback(msg, 3, status)
    assert len(alerts(caplog)) == 1 and f"status={status} " in alerts(caplog)[0]


def test_alerts_for_missed_and_unknown_but_not_delivered(msg, caplog):
    def boom(*a): raise ConnectionError("+919876543210")
    set_due(msg, -90); core.dispatch_due(boom)
    second = new_message(); set_due(second, -1); core.dispatch_due(boom)
    third = new_message(); set_due(third, -1); core.dispatch_due(lambda *a: "CA1")
    callback(third, 1, "completed", 9)
    assert row(third)["status"] == "delivered"
    assert [a.split()[1:3] for a in alerts(caplog)] == [
        [f"id={msg}", "status=missed"], [f"id={second}", "status=unknown"]]
    assert "919876543210" not in caplog.text


@pytest.mark.parametrize("late_status", ["busy", "completed"])
def test_stuck_call_is_never_redialled(msg, caplog, late_status):
    set_due(msg, -1); core.dispatch_due(lambda *a: "CA1")
    ago = lambda m: core.stamp(core.now() - timedelta(minutes=m))
    change(msg, calling_at=ago(29)); core.mark_stuck_calls()
    assert row(msg)["status"] == "calling"
    change(msg, calling_at=ago(31)); core.mark_stuck_calls(); core.mark_stuck_calls()
    assert row(msg)["status"] == "unknown"
    callback(msg, 1, late_status, 9)
    assert row(msg)["status"] == {"busy": "busy", "completed": "delivered"}[late_status]
    set_due(msg, -1); core.dispatch_due(lambda *a: pytest.fail())
    assert len(alerts(caplog)) == 1


def test_cleanup_deletes_only_old_finished_recordings(msg):
    day = 24 * 60
    has_audio = lambda i: core.blobs().get_blob_client(f"{i}.wav").exists()
    old = {s: new_message() for s in core.FINISHED + ("scheduled", "calling")}
    for s, i in old.items():
        change(i, status=s); set_due(i, -31 * day)
    change(msg, status="delivered"); set_due(msg, -29 * day)
    core.delete_old_recordings(); core.delete_old_recordings()
    assert {s for s, i in old.items() if has_audio(i)} == {"scheduled", "calling"}
    assert has_audio(msg)
    assert {s: row(i)["status"] for s, i in old.items()} == {s: s for s in old}
    assert row(old["delivered"])["audio_deleted"] is True


def test_timers_run_the_right_jobs(monkeypatch):
    ran = []
    for name in ("mark_stuck_calls", "dispatch_due", "delete_old_recordings"):
        monkeypatch.setattr(core, name, lambda name=name: ran.append(name))
    FN["every_minute"](None); FN["every_day"](None)
    assert ran == ["mark_stuck_calls", "dispatch_due", "delete_old_recordings"]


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
