import hmac
import json
import os
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import azure.functions as func
from azure.core.exceptions import ResourceNotFoundError
from twilio.request_validator import RequestValidator

import core

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)
PUBLIC = func.AuthLevel.ANONYMOUS  # no function key; each route does its own check
LOCAL_ORIGIN = "http://localhost:7071"
SIGN_IN = "/.auth/login/aad?post_login_redirect_uri=/api/app"


def reply(data, status=200):
    return func.HttpResponse(json.dumps(data), status_code=status, mimetype="application/json")


def local_dev():
    """LOCAL_DEV=1 skips sign-in, but never in Azure, which always sets these names."""
    in_azure = os.environ.get("WEBSITE_INSTANCE_ID") or os.environ.get("WEBSITE_SITE_NAME")
    return os.environ.get("LOCAL_DEV", "").strip() == "1" and not in_azure


def is_direct(req):
    """True if the request came straight to localhost, not through a public tunnel."""
    host = urlsplit("//" + req.headers.get("Host", "")).hostname
    forwarded = any(k.lower().startswith(("x-forwarded-", "forwarded")) for k in req.headers)
    return host in ("localhost", "127.0.0.1") and not forwarded


def check_access(req, is_page=False):
    """Return a refusal, or None if this request may continue."""
    origins = [os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/").lower()]
    if local_dev():
        if not is_direct(req):
            return reply({"error": f"In local development, use {LOCAL_ORIGIN}/api/app."}, 403)
        origins.append(LOCAL_ORIGIN)
    else:
        allowed = os.environ.get("ALLOWED_USER_ID", "").strip()
        # Azure removes a faked user id header only while its sign-in feature is on.
        if not allowed or os.environ.get("WEBSITE_AUTH_ENABLED", "").lower() != "true":
            return reply({"error": "Access is not set up."}, 403)
        user = req.headers.get("X-MS-CLIENT-PRINCIPAL-ID", "")
        if not user:
            if is_page:
                return func.HttpResponse(status_code=302, headers={"Location": SIGN_IN})
            return reply({"error": "Please reload the page to sign in."}, 401)
        if user != allowed:
            return reply({"error": "This account does not have access."}, 403)
    if req.method in ("POST", "DELETE"):
        origin = req.headers.get("Origin", "").lower()
        if not origin or origin not in origins:
            return reply({"error": "This request came from another site."}, 403)
    return None


def view(e):
    keys = ("to", "due_at", "status", "attempts", "call_seconds", "error")
    return {"id": e["RowKey"], **{k: e[k] for k in keys if k in e}}


@app.route(route="app", methods=["GET"], auth_level=PUBLIC)
def page(req: func.HttpRequest) -> func.HttpResponse:
    if refused := check_access(req, is_page=True):
        return refused
    html = Path(__file__).with_name("page.html").read_text(encoding="utf-8")
    return func.HttpResponse(html, mimetype="text/html")


@app.route(route="messages", methods=["POST"], auth_level=PUBLIC)
def create(req: func.HttpRequest) -> func.HttpResponse:
    if refused := check_access(req):
        return refused
    audio = req.files.get("audio")
    if not audio:
        return reply({"error": "Record a message first."}, 400)
    try:
        entity = core.create_message(
            req.form.get("to"), req.form.get("send_at"), audio.read(core.MAX_AUDIO_BYTES + 1))
    except core.BadRequest as error:
        return reply({"error": str(error)}, 400)
    return reply(view(entity), 201)


@app.route(route="messages/{id}", methods=["GET"], auth_level=PUBLIC)
def status(req: func.HttpRequest) -> func.HttpResponse:
    if refused := check_access(req):
        return refused
    try:
        return reply(view(core.table().get_entity(core.PARTITION, req.route_params["id"])))
    except ResourceNotFoundError:
        return reply({"error": "Not found"}, 404)


@app.route(route="messages/{id}", methods=["DELETE"], auth_level=PUBLIC)
def cancel(req: func.HttpRequest) -> func.HttpResponse:
    if refused := check_access(req):
        return refused
    try:
        done = core.cancel_message(req.route_params["id"])
    except ResourceNotFoundError:
        return reply({"error": "Not found"}, 404)
    return reply({"cancelled": done}, 200 if done else 409)


@app.route(route="twiml/{id}", methods=["GET", "POST"], auth_level=PUBLIC)
def twiml(req: func.HttpRequest) -> func.HttpResponse:
    """Twilio asks here what to do on the call. It uses POST by default."""
    message_id = req.route_params["id"]
    given = req.params.get("token", "").encode()
    if not hmac.compare_digest(given, core.twiml_token(message_id).encode()):
        return func.HttpResponse(status_code=403)
    return func.HttpResponse(core.twiml(message_id), mimetype="text/xml")


@app.route(route="audio/{id}", methods=["GET"], auth_level=PUBLIC)
def audio(req: func.HttpRequest) -> func.HttpResponse:
    """Twilio downloads the recording here; the token keeps it private."""
    message_id = req.route_params["id"]
    given = req.params.get("token", "").encode()
    if not hmac.compare_digest(given, core.audio_token(message_id).encode()):
        return func.HttpResponse(status_code=403)
    try:
        data = core.blobs().download_blob(f"{message_id}.wav").readall()
    except ResourceNotFoundError:
        return func.HttpResponse(status_code=404)
    return func.HttpResponse(data, mimetype="audio/wav")


@app.route(route="call-status/{id}/{attempt:int}", methods=["POST"], auth_level=PUBLIC)
def call_status(req: func.HttpRequest) -> func.HttpResponse:
    """Twilio reports the final result here. Unsigned requests are rejected."""
    form = dict(parse_qsl(req.get_body().decode(), keep_blank_values=True))
    url = os.environ["PUBLIC_BASE_URL"].rstrip("/") + urlsplit(req.url).path
    validator = RequestValidator(os.environ["TWILIO_AUTH_TOKEN"])
    if not validator.validate(url, form, req.headers.get("X-Twilio-Signature", "")):
        return func.HttpResponse(status_code=403)
    try:
        core.record_result(req.route_params["id"], int(req.route_params["attempt"]),
                           form.get("CallStatus", ""), int(form.get("CallDuration") or 0))
    except ResourceNotFoundError:
        return func.HttpResponse(status_code=404)
    return func.HttpResponse(status_code=204)


@app.timer_trigger(schedule="0 * * * * *", arg_name="timer")
def every_minute(timer: func.TimerRequest) -> None:
    core.mark_stuck_calls()
    core.dispatch_due()


@app.timer_trigger(schedule="0 30 20 * * *", arg_name="timer")  # 20:30 UTC is 2:00 AM in India
def every_day(timer: func.TimerRequest) -> None:
    core.delete_old_recordings()
