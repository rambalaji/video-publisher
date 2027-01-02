"""Uploads one approved reel to one channel's own YouTube account through the Data API (resumable upload).

The refresh token is exchanged for a short-lived access token, an upload session is opened with the title and
description, and the file is sent once. The video is unlisted unless the caller asks for public (never private), not
made for kids, and subscribers are not notified. The access token travels only in the Authorization header and only
to a googleapis.com address; no token or response body is copied into an error, only the HTTP status and Google's one-word reason.

Once the file has been sent, anything that is not a clear refusal (5xx, network error, an answer without a video id)
raises PublishUnknown, so the job records it for a human check instead of uploading a second copy."""
import http.client
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlencode, urlparse

from video_publisher.platforms import YOUTUBE_PRIVACIES, YOUTUBE_UNLISTED
from video_publisher.publishing import PublishError, PublishUnknown

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos?" + urlencode(
    {"uploadType": "resumable", "part": "snippet,status", "notifySubscribers": "false"})
UPLOAD_HOST_SUFFIX = ".googleapis.com"
TITLE_MAX_CHARS = 100
DESCRIPTION_MAX_BYTES = 5000
HTTP_TIMEOUT_SECONDS = 30
UPLOAD_TIMEOUT_SECONDS = 300
SERVER_ERROR_FLOOR = 500
VIDEO_TYPE = "video/mp4"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{6,20}")
REASON = re.compile(r"[A-Za-z_]{1,60}")
CREDENTIAL_FIELDS = ("client_id", "client_secret", "refresh_token")

# (fields) -> json; (url, access_token, metadata, size) -> session URL; (url, access_token, data) -> json.
TokenPost = Callable[[dict], dict]
Start = Callable[[str, str, dict, int], str]
Put = Callable[[str, str, bytes], dict]


def _reason(error: urllib.error.HTTPError) -> str:
    """Google's short error word (`quotaExceeded`, `invalid_grant`), never the message or body."""
    try:
        body = json.loads(error.read())["error"]
        reason = body if isinstance(body, str) else body["errors"][0]["reason"]
    except (ValueError, KeyError, IndexError, TypeError, OSError, http.client.HTTPException):
        return ""
    return f" ({reason})" if isinstance(reason, str) and REASON.fullmatch(reason) else ""


def _open(request: urllib.request.Request, timeout: int, step: str, read: Callable):
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return read(response)
    except urllib.error.HTTPError as exc:
        raise PublishError(f"{step} failed: HTTP {exc.code}{_reason(exc)}", exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise PublishError(f"{step} failed: network error ({type(exc).__name__})") from None
    except ValueError:
        raise PublishError(f"{step} failed: the response was not JSON") from None


def _json(response) -> dict:
    return json.loads(response.read())


def _token_post(fields: dict) -> dict:
    request = urllib.request.Request(TOKEN_URL, data=urlencode(fields).encode(), method="POST")
    return _open(request, HTTP_TIMEOUT_SECONDS, "youtube login", _json)


def _start(url: str, access_token: str, metadata: dict, size: int) -> str:
    request = urllib.request.Request(url, data=json.dumps(metadata).encode(), method="POST", headers={
        "Authorization": f"Bearer {access_token}", "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": VIDEO_TYPE})
    return _open(request, HTTP_TIMEOUT_SECONDS, "youtube upload start",
                 lambda response: response.headers.get("Location", ""))


def _put(url: str, access_token: str, data: bytes) -> dict:
    request = urllib.request.Request(url, data=data, method="PUT", headers={
        "Authorization": f"Bearer {access_token}", "Content-Type": VIDEO_TYPE})
    return _open(request, UPLOAD_TIMEOUT_SECONDS, "youtube upload", _json)


class YouTubePublisher:
    def __init__(self, token_post: TokenPost = _token_post, start: Start = _start, put: Put = _put):
        self._token, self._start, self._put = token_post, start, put

    def publish(self, reel: Path, title: str, description: str, credentials: Mapping[str, str],
                synthetic: bool = False, privacy: str = YOUTUBE_UNLISTED) -> str:
        """Returns the video id. Raises PublishError, or PublishUnknown if it may be on the channel.
        `synthetic` sets status.containsSyntheticMedia; off, the field is not sent. `privacy` is unlisted or public."""
        if privacy not in YOUTUBE_PRIVACIES:
            raise PublishError(f"youtube privacy must be one of {', '.join(YOUTUBE_PRIVACIES)}; nothing was sent")
        for field in CREDENTIAL_FIELDS:
            if not credentials.get(field):
                raise PublishError(f"{field} is not set")
        _check_text(title, description)
        granted = self._token({"grant_type": "refresh_token",
                               **{field: credentials[field] for field in CREDENTIAL_FIELDS}})
        access_token = granted.get("access_token") if isinstance(granted, dict) else None
        if not access_token:
            raise PublishError("youtube login returned no access token")
        data = reel.read_bytes()
        session = self._start(UPLOAD_URL, access_token, {
            "snippet": {"title": title, "description": description},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False,
                       **({"containsSyntheticMedia": True} if synthetic else {})}}, len(data))
        address = urlparse(session)
        if address.scheme != "https" or not (address.hostname or "").endswith(UPLOAD_HOST_SUFFIX):
            raise PublishError("youtube gave no usable upload address; nothing was sent")
        return self._send(session, access_token, data)

    def _send(self, session: str, access_token: str, data: bytes) -> str:
        unknown = "youtube upload: result unknown, the video may be there; check the channel by hand"
        try:
            body = self._put(session, access_token, data)
        except PublishError as exc:
            if exc.status is not None and exc.status < SERVER_ERROR_FLOOR:
                raise
            raise PublishUnknown(f"{unknown} ({exc})") from None
        video_id = body.get("id") if isinstance(body, dict) else None
        if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
            raise PublishUnknown(unknown)
        return video_id


def _check_text(title: str, description: str) -> None:
    """Refused, never shortened: what goes up is what the approver saw."""
    if not title or len(title) > TITLE_MAX_CHARS:
        raise PublishError(f"the YouTube title must be 1 to {TITLE_MAX_CHARS} characters")
    if len(description.encode()) > DESCRIPTION_MAX_BYTES:
        raise PublishError(f"the YouTube description is over {DESCRIPTION_MAX_BYTES} bytes")
    if any(mark in title or mark in description for mark in "<>"):
        raise PublishError("YouTube does not accept < or > in a title or description")
