"""Posts one approved reel to one Meta platform (a Facebook Page reel or an Instagram reel) through the Graph API.

Both platforms use Meta's resumable upload: create a container, send the file bytes to rupload.facebook.com, then
publish. Instagram must finish processing before it can be published, so it is polled a bounded number of times.

What this module never does: put the token in a URL, a log or an error message (it travels only in the
Authorization header); copy a response body into an error (only the HTTP status and Meta's numeric error code);
touch ads, boosting or any read endpoint other than the status of its own upload. Captions are sent exactly as the
draft holds them. Account ids come only from the channel's secrets.

A failure after the publish request was sent, where Meta may already have posted (timeout, network error, 5xx),
raises PublishUnknown, so the job records the platform as needing a human check instead of posting it again."""
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlencode

from video_publisher.publishing import PublishError as MetaError
from video_publisher.publishing import PublishUnknown

GRAPH_VERSION = "v27.0"
GRAPH = f"https://graph.facebook.com/{GRAPH_VERSION}"
RUPLOAD_FACEBOOK = f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}"
RUPLOAD_INSTAGRAM = f"https://rupload.facebook.com/ig-api-upload/{GRAPH_VERSION}"
HTTP_TIMEOUT_SECONDS = 30
UPLOAD_TIMEOUT_SECONDS = 300
POLL_INTERVAL_SECONDS = 60  # Meta asks for at most one status query a minute
AI_FLAG = "is_ai_generated"  # Graph API v27: video_reels and ig-user/media, a self-declared AI label
AI_FLAG_VALUE = "true"
POLL_MAX_ATTEMPTS = 5
SERVER_ERROR_FLOOR = 500
# A refused Instagram container or file upload has posted nothing, so it is tried again on a fresh container.
# Card 151 (1 Jan 2027) was refused twice with HTTP 400 and accepted unchanged on the third try.
IG_UPLOAD_ATTEMPTS = 3
IG_UPLOAD_RETRY_SECONDS = 60

FACEBOOK = "facebook"
INSTAGRAM = "instagram"
PLATFORMS = (FACEBOOK, INSTAGRAM)

IG_FINISHED = "FINISHED"
IG_IN_PROGRESS = "IN_PROGRESS"
IG_FAILED = ("ERROR", "EXPIRED")

# (url, token, fields) -> json; (url, token, data) -> json; (url, token) -> json. Tests pass fakes.
FormPost = Callable[[str, str, dict], dict]
Upload = Callable[[str, str, bytes], dict]
Get = Callable[[str, str], dict]


# Meta's upload host answers a refused file with `debug_info` {type, message} and no numeric code. Only those two
# fields are kept, cut down to safe characters; long runs of letters and digits (a token shape) are dropped.
REASON_TYPE = re.compile(r"[A-Za-z]{1,64}")
REASON_UNSAFE = re.compile(r"[^A-Za-z0-9 .,:;'()/_-]")
REASON_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]{24,}")
REASON_MAX_CHARS = 160


def _safe_text(text: str) -> str:
    return REASON_TOKEN_SHAPE.sub("[dropped]", REASON_UNSAFE.sub("", text)).strip()[:REASON_MAX_CHARS]


def _meta_detail(error: urllib.error.HTTPError) -> str:
    """'Meta error code N[, subcode M][, Type: message]' from an error body, never the body itself."""
    try:
        body = json.loads(error.read())
    except (ValueError, AttributeError, OSError, http.client.HTTPException):
        return "Meta error code none"
    if not isinstance(body, dict):
        return "Meta error code none"
    graph = body.get("error") if isinstance(body.get("error"), dict) else {}
    code, subcode = graph.get("code"), graph.get("error_subcode")
    detail = f"Meta error code {code if isinstance(code, int) else 'none'}"
    if isinstance(subcode, int):
        detail += f", subcode {subcode}"
    debug = body.get("debug_info") if isinstance(body.get("debug_info"), dict) else {}
    kind, message = debug.get("type"), debug.get("message")
    if isinstance(kind, str) and REASON_TYPE.fullmatch(kind):
        detail += f", {kind}"
        if isinstance(message, str):
            safe = _safe_text(message)
            if safe:
                detail += f": {safe}"
    return detail


def _send(request: urllib.request.Request, timeout: int, step: str) -> dict:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise MetaError(f"{step} failed: HTTP {exc.code}, {_meta_detail(exc)}", exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise MetaError(f"{step} failed: network error ({type(exc).__name__})") from None
    except ValueError:
        raise MetaError(f"{step} failed: the response was not JSON") from None


def _form_post(url: str, token: str, fields: dict) -> dict:
    request = urllib.request.Request(url, data=urlencode(fields).encode(), method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded", "Authorization": f"Bearer {token}"})
    return _send(request, HTTP_TIMEOUT_SECONDS, url.rsplit("/", 1)[-1])


def _upload(url: str, token: str, data: bytes) -> dict:
    request = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(data)),
        "Content-Type": "application/octet-stream"})
    return _send(request, UPLOAD_TIMEOUT_SECONDS, "upload")


def _get(url: str, token: str) -> dict:
    request = urllib.request.Request(url, method="GET", headers={"Authorization": f"Bearer {token}"})
    return _send(request, HTTP_TIMEOUT_SECONDS, "status")


def _id(body: dict, key: str, step: str) -> str:
    value = body.get(key) if isinstance(body, dict) else None
    if not isinstance(value, str) or not value:
        raise MetaError(f"{step} returned no {key}")
    return value


class MetaPublisher:
    """One platform per call, so the job can record each success before trying the next."""

    def __init__(self, form_post: FormPost = _form_post, upload: Upload = _upload, get: Get = _get,
                 sleep: Callable[[float], None] = time.sleep):
        self._form, self._upload, self._get, self._sleep = form_post, upload, get, sleep

    def publish(self, platform: str, reel: Path, caption: str, credentials: Mapping[str, str],
                synthetic: bool = False) -> str:
        """`synthetic`: label the post as made with AI (Meta's `is_ai_generated`). Off, no flag is sent."""
        label = {AI_FLAG: AI_FLAG_VALUE} if synthetic else {}
        token = credentials.get("page_access_token", "")
        if not token:
            raise MetaError("page_access_token is not set")
        if platform == FACEBOOK:
            return self._facebook(reel, caption, token, _account(credentials, "page_id"), label)
        if platform == INSTAGRAM:
            return self._instagram(reel, caption, token, _account(credentials, "ig_business_id"), label)
        raise MetaError(f"unknown platform {platform!r}")

    def _facebook(self, reel: Path, caption: str, token: str, page_id: str, label: dict) -> str:
        endpoint = f"{GRAPH}/{page_id}/video_reels"
        video_id = _id(self._form(endpoint, token, {"upload_phase": "start"}), "video_id", "facebook start")
        uploaded = self._upload(f"{RUPLOAD_FACEBOOK}/{video_id}", token, reel.read_bytes())
        if not isinstance(uploaded, dict) or uploaded.get("success") is not True:
            raise MetaError("facebook upload was not accepted")
        _publishing(lambda: self._form(endpoint, token, {
            "video_id": video_id, "upload_phase": "finish", "video_state": "PUBLISHED", "description": caption,
            **label,  # sent with the description; Meta's reference does not say which phase takes it
        }), "facebook publish", lambda body: body.get("success") is True)
        return video_id

    def _instagram(self, reel: Path, caption: str, token: str, ig_user_id: str, label: dict) -> str:
        container = self._instagram_upload(reel, caption, token, ig_user_id, label)
        self._wait_for_instagram(container, token)
        body = _publishing(lambda: self._form(f"{GRAPH}/{ig_user_id}/media_publish", token, {"creation_id": container}),
                           "instagram publish", lambda body: isinstance(body.get("id"), str) and bool(body["id"]))
        return body["id"]

    def _instagram_upload(self, reel: Path, caption: str, token: str, ig_user_id: str, label: dict) -> str:
        """A container with the file accepted. Before media_publish nothing is posted, so a refusal is retried."""
        reasons = []
        for attempt in range(1, IG_UPLOAD_ATTEMPTS + 1):
            container = None
            try:
                container = _id(self._form(f"{GRAPH}/{ig_user_id}/media", token, {
                    "media_type": "REELS", "upload_type": "resumable", "caption": caption, **label}),
                    "id", "instagram container")
                uploaded = self._upload(f"{RUPLOAD_INSTAGRAM}/{container}", token, reel.read_bytes())
                if not isinstance(uploaded, dict) or uploaded.get("success") is not True:
                    raise MetaError("instagram upload was not accepted")
                return container
            except MetaError as exc:
                reason = f"attempt {attempt}: {exc}{self._container_status(container, token)}"
                reasons.append(reason)
                print(f"instagram {reason}", file=sys.stderr)  # the run log keeps every attempt's reason
            if attempt < IG_UPLOAD_ATTEMPTS:
                self._sleep(IG_UPLOAD_RETRY_SECONDS)
        raise MetaError(f"instagram upload refused {IG_UPLOAD_ATTEMPTS} times; nothing was published. "
                        + "; ".join(reasons))

    def _container_status(self, container: str | None, token: str) -> str:
        """Meta's own status line for a refused container, for the log. Empty when there is none to read."""
        if container is None:
            return ""
        try:
            answer = self._get(f"{GRAPH}/{container}?fields=status_code,status", token)
        except MetaError:
            return ""
        if not isinstance(answer, dict):
            return ""
        parts = [_safe_text(answer[key]) for key in ("status_code", "status") if isinstance(answer.get(key), str)]
        parts = [part for part in parts if part]
        return f" (container: {', '.join(parts)})" if parts else ""

    def _wait_for_instagram(self, container: str, token: str) -> None:
        for attempt in range(POLL_MAX_ATTEMPTS):
            answer = self._get(f"{GRAPH}/{container}?fields=status_code", token)
            status = answer.get("status_code") if isinstance(answer, dict) else None
            if status == IG_FINISHED:
                return
            if status in IG_FAILED:
                raise MetaError(f"instagram processing ended in {status}")
            if status != IG_IN_PROGRESS:
                raise MetaError(f"instagram processing returned an unexpected status {status!r}")
            if attempt + 1 < POLL_MAX_ATTEMPTS:
                self._sleep(POLL_INTERVAL_SECONDS)
        raise MetaError(f"instagram processing did not finish after {POLL_MAX_ATTEMPTS} checks; nothing was published")


def _account(credentials: Mapping[str, str], field: str) -> str:
    value = credentials.get(field, "")
    if not value:
        raise MetaError(f"{field} is not set")
    return value


def _publishing(call: Callable[[], dict], step: str, succeeded: Callable[[dict], bool]) -> dict:
    """The publish request itself. A clear 4xx means Meta refused it; anything else may have posted."""
    try:
        body = call()
    except MetaError as exc:
        if exc.status is not None and exc.status < SERVER_ERROR_FLOOR:
            raise
        raise PublishUnknown(f"{step}: result unknown, Meta may have posted ({exc}); check the account by hand") from None
    if not isinstance(body, dict) or not succeeded(body):
        raise PublishUnknown(f"{step}: Meta answered without confirming the post; check the account by hand")
    return body

