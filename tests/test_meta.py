"""MetaPublisher against fake HTTP: what it sends, when it stops, and that a maybe-posted result is never a refusal."""
import http.client
import urllib.error

import pytest

from video_publisher import meta as meta_module
from video_publisher.meta import (
    GRAPH,
    IG_UPLOAD_ATTEMPTS,
    IG_UPLOAD_RETRY_SECONDS,
    POLL_INTERVAL_SECONDS,
    POLL_MAX_ATTEMPTS,
    RUPLOAD_FACEBOOK,
    RUPLOAD_INSTAGRAM,
    MetaError,
    MetaPublisher,
    PublishUnknown,
)

TOKEN = "tok-secret"
CREDENTIALS = {"page_access_token": TOKEN, "page_id": "page-1", "ig_business_id": "ig-1"}
CAPTION = "Still paying for that?\nLink in bio"
REEL_BYTES = b"mp4-bytes"


class Meta:
    """Answers by URL suffix. A value that is an exception is raised instead of returned."""

    def __init__(self, posts=None, uploads=None, statuses=None):
        self.posts = {"video_reels": [{"video_id": "vid-1"}, {"success": True}],
                      "media": [{"id": "container-1"}], "media_publish": [{"id": "ig-post-1"}], **(posts or {})}
        self.uploads = uploads or [{"success": True}]
        self.statuses = statuses or [{"status_code": "FINISHED"}]
        self.sent, self.uploaded, self.polled, self.slept = [], [], [], []

    @staticmethod
    def _next(queue):
        value = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(value, Exception):
            raise value
        return value

    def form_post(self, url, token, fields):
        assert token == TOKEN
        self.sent.append((url, dict(fields)))
        return self._next(self.posts[url.rsplit("/", 1)[-1]])

    def upload(self, url, token, data):
        assert token == TOKEN
        self.uploaded.append((url, data))
        return self._next(self.uploads)

    def get(self, url, token):
        assert token == TOKEN
        self.polled.append(url)
        return self._next(self.statuses)

    def publisher(self):
        return MetaPublisher(self.form_post, self.upload, self.get, self.slept.append)


@pytest.fixture
def reel(tmp_path):
    path = tmp_path / "reel.mp4"
    path.write_bytes(REEL_BYTES)
    return path


def test_facebook_starts_uploads_and_publishes_with_the_caption_verbatim(reel):
    meta = Meta()
    assert meta.publisher().publish("facebook", reel, CAPTION, CREDENTIALS) == "vid-1"
    assert meta.sent == [
        (f"{GRAPH}/page-1/video_reels", {"upload_phase": "start"}),
        (f"{GRAPH}/page-1/video_reels", {"video_id": "vid-1", "upload_phase": "finish",
                                         "video_state": "PUBLISHED", "description": CAPTION}),
    ]
    assert meta.uploaded == [(f"{RUPLOAD_FACEBOOK}/vid-1", REEL_BYTES)]
    assert meta.polled == []


def test_instagram_creates_uploads_waits_and_publishes(reel):
    meta = Meta(statuses=[{"status_code": "IN_PROGRESS"}, {"status_code": "FINISHED"}])
    assert meta.publisher().publish("instagram", reel, CAPTION, CREDENTIALS) == "ig-post-1"
    assert meta.sent == [
        (f"{GRAPH}/ig-1/media", {"media_type": "REELS", "upload_type": "resumable", "caption": CAPTION}),
        (f"{GRAPH}/ig-1/media_publish", {"creation_id": "container-1"}),
    ]
    assert meta.uploaded == [(f"{RUPLOAD_INSTAGRAM}/container-1", REEL_BYTES)]
    assert len(meta.polled) == 2 and meta.slept == [POLL_INTERVAL_SECONDS]


@pytest.mark.parametrize("missing", ["page_access_token", "page_id"])
def test_missing_facebook_credentials_stop_before_any_request(reel, missing):
    meta = Meta()
    with pytest.raises(MetaError, match=f"{missing} is not set"):
        meta.publisher().publish("facebook", reel, CAPTION, {**CREDENTIALS, missing: ""})
    assert meta.sent == []


def test_missing_instagram_account_stops_before_any_request(reel):
    meta = Meta()
    with pytest.raises(MetaError, match="ig_business_id is not set"):
        meta.publisher().publish("instagram", reel, CAPTION, {**CREDENTIALS, "ig_business_id": ""})
    assert meta.sent == []


def test_an_unknown_platform_is_refused(reel):
    with pytest.raises(MetaError, match="unknown platform"):
        Meta().publisher().publish("tiktok", reel, CAPTION, CREDENTIALS)


@pytest.mark.parametrize("platform", ["facebook", "instagram"])
def test_an_upload_meta_does_not_accept_never_publishes(reel, platform):
    meta = Meta(uploads=[{"success": False}])
    with pytest.raises(MetaError, match="upload was not accepted") as caught:
        meta.publisher().publish(platform, reel, CAPTION, CREDENTIALS)
    assert not isinstance(caught.value, PublishUnknown)
    # Instagram tries a fresh container each time; neither platform ever reaches its publish call.
    assert len(meta.sent) == (1 if platform == "facebook" else IG_UPLOAD_ATTEMPTS)
    assert not any(url.endswith(("media_publish",)) or fields.get("upload_phase") == "finish" for url, fields in meta.sent)


def test_a_start_without_a_video_id_is_a_refusal(reel):
    meta = Meta(posts={"video_reels": [{}]})
    with pytest.raises(MetaError, match="returned no video_id"):
        meta.publisher().publish("facebook", reel, CAPTION, CREDENTIALS)
    assert meta.uploaded == []


@pytest.mark.parametrize("status", ["ERROR", "EXPIRED"])
def test_instagram_processing_failure_never_publishes(reel, status):
    meta = Meta(statuses=[{"status_code": status}])
    with pytest.raises(MetaError, match=f"ended in {status}"):
        meta.publisher().publish("instagram", reel, CAPTION, CREDENTIALS)
    assert not any(url.endswith("media_publish") for url, _ in meta.sent)


def test_instagram_still_processing_after_the_last_check_never_publishes(reel):
    meta = Meta(statuses=[{"status_code": "IN_PROGRESS"}])
    with pytest.raises(MetaError, match="did not finish"):
        meta.publisher().publish("instagram", reel, CAPTION, CREDENTIALS)
    assert len(meta.polled) == POLL_MAX_ATTEMPTS and len(meta.slept) == POLL_MAX_ATTEMPTS - 1
    assert not any(url.endswith("media_publish") for url, _ in meta.sent)


def test_an_unexpected_instagram_status_stops(reel):
    with pytest.raises(MetaError, match="unexpected status"):
        Meta(statuses=[{"status_code": "PUBLISHED"}]).publisher().publish("instagram", reel, CAPTION, CREDENTIALS)


def finish_fails(error):
    return Meta(posts={"video_reels": [{"video_id": "vid-1"}, error]})


def test_a_4xx_on_the_publish_call_is_a_refusal_not_an_unknown(reel):
    with pytest.raises(MetaError) as caught:
        finish_fails(MetaError("video_reels failed: HTTP 400, Meta error code 100", 400)).publisher().publish(
            "facebook", reel, CAPTION, CREDENTIALS)
    assert not isinstance(caught.value, PublishUnknown)


@pytest.mark.parametrize("error", [
    MetaError("video_reels failed: HTTP 503, Meta error code 2", 503),
    MetaError("video_reels failed: network error (TimeoutError)"),
], ids=["5xx", "network"])
def test_a_5xx_or_network_error_on_the_publish_call_may_have_posted(reel, error):
    with pytest.raises(PublishUnknown, match="Meta may have posted"):
        finish_fails(error).publisher().publish("facebook", reel, CAPTION, CREDENTIALS)


@pytest.mark.parametrize("platform,posts", [
    ("facebook", {"video_reels": [{"video_id": "vid-1"}, {"success": False}]}),
    ("instagram", {"media_publish": [{}]}),
])
def test_a_publish_answer_that_does_not_confirm_the_post_is_unknown(reel, platform, posts):
    with pytest.raises(PublishUnknown, match="without confirming"):
        Meta(posts=posts).publisher().publish(platform, reel, CAPTION, CREDENTIALS)


def test_a_failure_before_publishing_is_never_unknown(reel):
    meta = Meta(posts={"video_reels": [MetaError("video_reels failed: network error (URLError)")]})
    with pytest.raises(MetaError) as caught:
        meta.publisher().publish("facebook", reel, CAPTION, CREDENTIALS)
    assert not isinstance(caught.value, PublishUnknown)


def test_the_token_never_appears_in_an_error(reel):
    errors = []
    for meta in (finish_fails(MetaError("x", 503)), Meta(uploads=[{"success": False}]),
                 Meta(statuses=[{"status_code": "ERROR"}])):
        for platform in ("facebook", "instagram"):
            try:
                meta.publisher().publish(platform, reel, CAPTION, CREDENTIALS)
            except MetaError as exc:
                errors.append(str(exc))
    assert errors and not any(TOKEN in message for message in errors)


def test_a_synthetic_post_is_labelled_on_both_platforms(reel):
    meta = Meta()
    meta.publisher().publish("facebook", reel, CAPTION, CREDENTIALS, synthetic=True)
    meta.publisher().publish("instagram", reel, CAPTION, CREDENTIALS, synthetic=True)
    finish = meta.sent[1][1]
    container = next(fields for url, fields in meta.sent if url.endswith("/media"))
    assert finish["is_ai_generated"] == "true" and container["is_ai_generated"] == "true"
    assert "is_ai_generated" not in meta.sent[0][1]  # the start phase carries no metadata


def test_no_ai_label_is_sent_unless_asked(reel):
    meta = Meta()
    meta.publisher().publish("facebook", reel, CAPTION, CREDENTIALS)
    meta.publisher().publish("instagram", reel, CAPTION, CREDENTIALS)
    assert not any("is_ai_generated" in fields for _, fields in meta.sent)


# --- answers that are not what Meta documents: never a crash, never a retry ---------------------------------------

class _BrokenBody:
    def read(self, *args):
        raise http.client.IncompleteRead(b"")

    def close(self):
        pass


@pytest.mark.parametrize("error", [http.client.RemoteDisconnected("gone"), http.client.IncompleteRead(b"x")])
def test_a_broken_http_answer_is_a_meta_error_not_a_crash(monkeypatch, error):
    def urlopen(request, timeout):
        raise error
    monkeypatch.setattr(meta_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(MetaError, match="network error") as raised:
        meta_module._form_post(f"{GRAPH}/ig-1/media_publish", TOKEN, {"creation_id": "c"})
    assert raised.value.status is None and TOKEN not in str(raised.value)


def test_an_error_body_that_cannot_be_read_still_gives_the_status(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(GRAPH, 400, "Bad", {}, _BrokenBody())
    monkeypatch.setattr(meta_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(MetaError, match="HTTP 400, Meta error code none"):
        meta_module._get(f"{GRAPH}/c", TOKEN)


def test_a_dropped_connection_on_the_publish_call_may_have_posted(reel):
    fake = Meta(posts={"media_publish": [MetaError("media_publish failed: network error (RemoteDisconnected)")]})
    with pytest.raises(PublishUnknown):
        fake.publisher().publish("instagram", reel, CAPTION, CREDENTIALS)


@pytest.mark.parametrize("platform,posts", [
    ("facebook", {"video_reels": [{"video_id": "vid-1"}, ["success"]]}),
    ("instagram", {"media_publish": [["ig-post-1"]]}),
])
def test_a_publish_answer_that_is_not_an_object_is_unknown(reel, platform, posts):
    with pytest.raises(PublishUnknown):
        Meta(posts=posts).publisher().publish(platform, reel, CAPTION, CREDENTIALS)


@pytest.mark.parametrize("fake", [
    lambda: Meta(posts={"video_reels": [["vid-1"]]}),
    lambda: Meta(uploads=[["ok"]]),
], ids=["start", "upload"])
def test_an_answer_that_is_not_an_object_before_publishing_is_a_refusal(reel, fake):
    with pytest.raises(MetaError) as raised:
        fake().publisher().publish("facebook", reel, CAPTION, CREDENTIALS)
    assert not isinstance(raised.value, PublishUnknown)


def test_an_instagram_status_that_is_not_an_object_stops(reel):
    fake = Meta(statuses=[["FINISHED"]])
    with pytest.raises(MetaError, match="unexpected status"):
        fake.publisher().publish("instagram", reel, CAPTION, CREDENTIALS)
    assert not any(url.endswith("media_publish") for url, _ in fake.sent)


def _refused(monkeypatch, body: bytes):
    import io
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(GRAPH, 400, "Bad", {}, io.BytesIO(body))
    monkeypatch.setattr(meta_module.urllib.request, "urlopen", urlopen)


def test_an_upload_refusal_names_metas_reason(monkeypatch):
    _refused(monkeypatch, b'{"debug_info":{"retriable":false,"type":"ProcessingFailedError","message":"Request processing failed"}}')
    with pytest.raises(MetaError, match=r"HTTP 400, Meta error code none, ProcessingFailedError: Request processing failed$"):
        meta_module._upload("https://rupload.facebook.com/ig-api-upload/v27.0/c", TOKEN, b"x")


def test_a_graph_refusal_names_its_subcode(monkeypatch):
    _refused(monkeypatch, b'{"error":{"code":100,"error_subcode":2207026,"message":"secret detail"}}')
    with pytest.raises(MetaError, match=r"Meta error code 100, subcode 2207026$") as raised:
        meta_module._get(f"{GRAPH}/c", TOKEN)
    assert "secret detail" not in str(raised.value)


def test_a_reason_never_carries_a_token_or_markup(monkeypatch):
    body = ('{"debug_info":{"type":"OAuthException","message":"<b>bad</b> token ' + TOKEN + 'EAAGm0PX4ZCpsBAabcdef1234567890"}}').encode()
    _refused(monkeypatch, body)
    with pytest.raises(MetaError) as raised:
        meta_module._get(f"{GRAPH}/c", TOKEN)
    text = str(raised.value)
    assert TOKEN not in text and "EAAGm0PX4ZCpsBA" not in text and "<" not in text and "[dropped]" in text


def test_an_odd_reason_type_is_left_out(monkeypatch):
    _refused(monkeypatch, b'{"debug_info":{"type":"bad type!","message":"m"}}')
    with pytest.raises(MetaError, match=r"Meta error code none$"):
        meta_module._get(f"{GRAPH}/c", TOKEN)


def test_a_refused_instagram_upload_is_retried_on_a_fresh_container_and_then_posts(reel, capsys):
    refused = MetaError("upload failed: HTTP 400, Meta error code none, ProcessingFailedError: Request processing failed", 400)
    meta = Meta(posts={"media": [{"id": "c-1"}, {"id": "c-2"}, {"id": "c-3"}]},
                uploads=[refused, refused, {"success": True}],
                statuses=[{"status_code": "ERROR", "status": "Error: upload refused"}, {"status_code": "ERROR"},
                          {"status_code": "FINISHED"}])
    assert meta.publisher().publish("instagram", reel, CAPTION, CREDENTIALS) == "ig-post-1"
    assert [url for url, _ in meta.uploaded] == [f"{RUPLOAD_INSTAGRAM}/c-{n}" for n in (1, 2, 3)]
    assert meta.slept == [IG_UPLOAD_RETRY_SECONDS, IG_UPLOAD_RETRY_SECONDS]
    assert sum(url.endswith("media_publish") for url, _ in meta.sent) == 1
    log = capsys.readouterr().err
    assert "attempt 1: upload failed: HTTP 400" in log and "ProcessingFailedError" in log
    assert "(container: ERROR, Error: upload refused)" in log and TOKEN not in log


def test_instagram_gives_up_after_its_attempts_with_every_reason_and_nothing_published(reel):
    meta = Meta(uploads=[MetaError("upload failed: HTTP 400, Meta error code none", 400)],
                statuses=[{"status_code": "ERROR"}])
    with pytest.raises(MetaError, match=f"refused {IG_UPLOAD_ATTEMPTS} times; nothing was published") as caught:
        meta.publisher().publish("instagram", reel, CAPTION, CREDENTIALS)
    assert not isinstance(caught.value, PublishUnknown)
    assert all(f"attempt {n}:" in str(caught.value) for n in range(1, IG_UPLOAD_ATTEMPTS + 1))
    assert not any(url.endswith("media_publish") for url, _ in meta.sent)


def test_a_container_that_cannot_be_created_is_retried_without_a_status_read(reel):
    meta = Meta(posts={"media": [MetaError("media failed: HTTP 500, Meta error code 2", 500), {"id": "c-2"}]})
    assert meta.publisher().publish("instagram", reel, CAPTION, CREDENTIALS) == "ig-post-1"
    assert meta.polled == [f"{GRAPH}/c-2?fields=status_code"]
