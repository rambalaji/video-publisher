"""The YouTube publisher against a fake Google: no network, and no token or response body ever reaches an error."""
import http.client
import urllib.error

import pytest

from video_publisher import youtube
from video_publisher.publishing import PublishError, PublishUnknown
from video_publisher.youtube import YouTubePublisher

CREDENTIALS = {"client_id": "cid", "client_secret": "sec-value", "refresh_token": "ref-value"}
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=abc"
REEL_BYTES = b"mp4 bytes"


class Google:
    def __init__(self, token=None, location=SESSION, put=None):
        self.calls = []
        self.token_reply = {"access_token": "acc-value"} if token is None else token
        self.location, self.put_reply = location, {"id": "dQw4w9WgXcQ"} if put is None else put

    def _reply(self, value):
        if isinstance(value, Exception):
            raise value
        return value

    def token(self, fields):
        self.calls.append(("token", fields))
        return self._reply(self.token_reply)

    def start(self, url, access_token, metadata, size):
        self.calls.append(("start", url, access_token, metadata, size))
        return self._reply(self.location)

    def put(self, url, access_token, data):
        self.calls.append(("put", url, access_token, data))
        return self._reply(self.put_reply)

    def publisher(self):
        return YouTubePublisher(token_post=self.token, start=self.start, put=self.put)


@pytest.fixture
def reel(tmp_path):
    path = tmp_path / "reel.mp4"
    path.write_bytes(REEL_BYTES)
    return path


def upload(google, reel, title="A headline", description="A caption", credentials=CREDENTIALS, **options):
    return google.publisher().publish(reel, title, description, credentials, **options)


def test_uploads_unlisted_not_for_kids_without_notifying_subscribers(reel):
    google = Google()
    assert upload(google, reel) == "dQw4w9WgXcQ"
    token, start, put = google.calls
    assert token[1] == {"grant_type": "refresh_token", **CREDENTIALS}
    assert "uploadType=resumable" in start[1] and "notifySubscribers=false" in start[1]
    assert start[2] == "acc-value" and start[4] == len(REEL_BYTES)
    assert start[3] == {"snippet": {"title": "A headline", "description": "A caption"},
                        "status": {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": False}}
    assert put[1:] == (SESSION, "acc-value", REEL_BYTES)


@pytest.mark.parametrize("missing", ["client_id", "client_secret", "refresh_token"])
def test_a_missing_credential_sends_nothing(reel, missing):
    google = Google()
    with pytest.raises(PublishError, match=f"{missing} is not set"):
        upload(google, reel, credentials={**CREDENTIALS, missing: ""})
    assert google.calls == []


@pytest.mark.parametrize("title,description", [
    ("", "d"), ("x" * 101, "d"), ("a <b>", "d"), ("t", "a > b"), ("t", "é" * 2501)])
def test_text_youtube_would_reject_is_refused_and_never_cut_down(reel, title, description):
    google = Google()
    with pytest.raises(PublishError):
        upload(google, reel, title=title, description=description)
    assert google.calls == []


@pytest.mark.parametrize("location", [
    "https://evil.example/upload", "http://www.googleapis.com/upload", "https://googleapis.com.evil.example/x", ""])
def test_the_token_is_only_sent_to_a_google_upload_address(reel, location):
    google = Google(location=location)
    with pytest.raises(PublishError, match="upload address"):
        upload(google, reel)
    assert [c[0] for c in google.calls] == ["token", "start"]


@pytest.mark.parametrize("google", [
    Google(token=PublishError("login failed: HTTP 400", 400)),
    Google(token={}),
    Google(location=PublishError("upload start failed: HTTP 403 (quotaExceeded)", 403)),
    Google(put=PublishError("upload failed: HTTP 400 (uploadLimitExceeded)", 400)),
], ids=["login-refused", "no-access-token", "start-refused", "put-refused"])
def test_a_clear_refusal_is_not_reported_as_unknown(reel, google):
    with pytest.raises(PublishError) as caught:
        upload(google, reel)
    assert not isinstance(caught.value, PublishUnknown)


@pytest.mark.parametrize("put", [
    PublishError("upload failed: HTTP 503", 503), PublishError("upload failed: network error (TimeoutError)"),
    {}, {"id": "not an id!"}], ids=["5xx", "network", "no-id", "bad-id"])
def test_once_the_file_is_sent_anything_unclear_is_unknown_and_never_retried(reel, put):
    google = Google(put=put)
    with pytest.raises(PublishUnknown, match="check the channel by hand") as caught:
        upload(google, reel)
    assert not any(secret in str(caught.value) for secret in ("acc-value", "ref-value", "sec-value"))
    assert [c[0] for c in google.calls].count("put") == 1


def test_a_synthetic_video_declares_synthetic_media(reel):
    google = Google()
    google.publisher().publish(reel, "A headline", "A caption", CREDENTIALS, synthetic=True)
    assert google.calls[1][3]["status"]["containsSyntheticMedia"] is True


def test_no_synthetic_media_flag_unless_asked(reel):
    google = Google()
    upload(google, reel)
    assert "containsSyntheticMedia" not in google.calls[1][3]["status"]


# --- answers that are not what Google documents: never a crash, never a retry -------------------------------------

class _BrokenBody:
    def read(self, *args):
        raise http.client.IncompleteRead(b"")

    def close(self):
        pass


@pytest.mark.parametrize("error", [http.client.RemoteDisconnected("gone"), http.client.IncompleteRead(b"x")])
def test_a_broken_http_answer_is_a_publish_error_not_a_crash(monkeypatch, error):
    def urlopen(request, timeout):
        raise error
    monkeypatch.setattr(youtube.urllib.request, "urlopen", urlopen)
    with pytest.raises(PublishError, match="network error") as raised:
        youtube._put(SESSION, "acc-value", b"x")
    assert raised.value.status is None and "acc-value" not in str(raised.value)


def test_an_error_body_that_cannot_be_read_still_gives_the_status(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(SESSION, 403, "Forbidden", {}, _BrokenBody())
    monkeypatch.setattr(youtube.urllib.request, "urlopen", urlopen)
    with pytest.raises(PublishError, match=r"HTTP 403$"):
        youtube._put(SESSION, "acc-value", b"x")


def test_a_dropped_connection_on_the_upload_may_have_posted(monkeypatch, reel):
    def urlopen(request, timeout):
        raise http.client.RemoteDisconnected("gone")
    monkeypatch.setattr(youtube.urllib.request, "urlopen", urlopen)
    google = Google()
    publisher = YouTubePublisher(token_post=google.token, start=google.start)  # the real _put
    with pytest.raises(PublishUnknown, match="result unknown"):
        publisher.publish(reel, "Title", "Words", CREDENTIALS)


@pytest.mark.parametrize("answer", [["dQw4w9WgXcQ"], "dQw4w9WgXcQ", None])
def test_an_upload_answer_that_is_not_an_object_is_unknown(reel, answer):
    google = Google()
    google.put_reply = answer
    with pytest.raises(PublishUnknown, match="result unknown"):
        google.publisher().publish(reel, "Title", "Words", CREDENTIALS)


def test_a_login_answer_that_is_not_an_object_sends_nothing(reel):
    google = Google(token=["acc-value"])
    with pytest.raises(PublishError, match="no access token"):
        google.publisher().publish(reel, "Title", "Words", CREDENTIALS)
    assert [call[0] for call in google.calls] == ["token"]


def test_a_public_upload_asks_google_for_public(reel):
    google = Google()
    upload(google, reel, privacy="public")
    assert google.calls[1][3]["status"]["privacyStatus"] == "public"


@pytest.mark.parametrize("privacy", ["private", "Public", "", "unlisted "])
def test_any_other_privacy_is_refused_before_login(reel, privacy):
    google = Google()
    with pytest.raises(PublishError, match="privacy must be one of unlisted, public"):
        upload(google, reel, privacy=privacy)
    assert google.calls == []
