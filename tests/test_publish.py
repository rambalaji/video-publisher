"""Publishing one approved video: the approval, the re-check, dry run and live, one marker per platform."""
import pytest

from tests.video_support import (
    AI_ENDING,
    APPROVER,
    BOT,
    CHANNEL_ID,
    DESCRIPTION,
    REQUEST,
    TITLE,
    Clock,
    FakeActions,
    Words,
    artifact_zip,
    channel_dir,
    evidence,
    evidence_zip,
    meta,
    mp4,
    no_text_check,
)
from video_publisher.build import start_build, video_ref
from video_publisher.channel import load_channel
from video_publisher.errors import Refused
from video_publisher.ledger import published
from video_publisher.publish import (
    UNKNOWN_POST,
    Approval,
    PublishRefused,
    marker_comment,
    needed_secrets,
    publish_approved,
)
from video_publisher.publishing import PublishError, PublishUnknown

SECRETS = {"CH_TEST_META_PAGE_ID": "page-1", "CH_TEST_META_PAGE_ACCESS_TOKEN": "tok-secret",
           "CH_TEST_META_IG_BUSINESS_ID": "ig-1", "CH_TEST_YOUTUBE_CLIENT_ID": "yt-id",
           "CH_TEST_YOUTUBE_CLIENT_SECRET": "yt-secret", "CH_TEST_YOUTUBE_REFRESH_TOKEN": "yt-refresh"}
LIVE = {**SECRETS, "PUBLISH_LIVE": "true"}


class Meta:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail or {}

    def publish(self, platform, reel, caption, credentials, synthetic=False):
        self.calls.append((platform, reel.read_bytes(), caption, dict(credentials), synthetic))
        if platform in self.fail:
            raise self.fail[platform]
        return f"{platform}-42"


class YouTube:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def publish(self, reel, title, description, credentials, synthetic=False, privacy="unlisted"):
        self.calls.append((reel.read_bytes(), title, description, dict(credentials), synthetic))
        self.privacy = privacy
        if self.fail:
            raise self.fail
        return "yt-42"


class Desk:
    """What a desk keeps between runs: the markers it wrote, as comments the ledger reads back."""

    def __init__(self, pin=""):
        self.marks, self.comments, self.pin = [], [], pin

    @property
    def done(self):
        return published(self.comments, BOT)

    def mark(self, platform, post):
        self.marks.append((platform, post))
        self.comments.append({"author": BOT, "body": marker_comment(platform, self.pin, post),
                              "created_at": "2026-12-28T00:00:00+00:00"})


@pytest.fixture
def built(tmp_path):
    """A built video in the test channel and its record."""
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path))
    actions, clock = FakeActions(), Clock()
    run_id, video = start_build(actions, channel, [], REQUEST, tmp_path / "b", no_text_check, clock=clock,
                                sleep=clock.sleep)
    return channel, actions, video_ref(channel, run_id, video)


def run(tmp_path, built, env=None, meta_pub=None, youtube=None, actions=None, approval=None, desk=None, channel=None,
        only=(), text_check=no_text_check):
    built_channel, built_actions, ref = built
    desk = desk or Desk()
    approval = approval or Approval(ref.pin(), APPROVER, True)
    return publish_approved(actions or built_actions, channel or built_channel, ref, approval, env or {},
                            youtube=youtube or YouTube(), meta=meta_pub or Meta(), workdir=tmp_path / "p",
                            text_check=text_check, done=desk.done, mark=desk.mark, only=only)


def refused(tmp_path, built, match, **kwargs):
    with pytest.raises(PublishRefused, match=match) as caught:
        run(tmp_path, built, **kwargs)
    return caught.value


def test_live_posts_the_approved_file_and_words_with_the_ai_flag_and_marks_each_platform(tmp_path, built):
    meta_pub, youtube, desk = Meta(), YouTube(), Desk()
    outcome = run(tmp_path, built, env=LIVE, meta_pub=meta_pub, youtube=youtube, desk=desk)
    assert outcome.live is True and outcome.pin == built[2].pin()
    assert outcome.detail == "published facebook=facebook-42 instagram=instagram-42 youtube=yt-42"
    assert outcome.targets == ("facebook", "instagram", "youtube")
    assert [(p, video, caption, synthetic) for p, video, caption, _, synthetic in meta_pub.calls] == [
        ("facebook", mp4(), DESCRIPTION, True), ("instagram", mp4(), DESCRIPTION, True)]
    assert meta_pub.calls[0][3] == {"page_id": "page-1", "page_access_token": "tok-secret", "ig_business_id": "ig-1"}
    assert youtube.calls == [(mp4(), TITLE, DESCRIPTION, {"client_id": "yt-id", "client_secret": "yt-secret",
                                                          "refresh_token": "yt-refresh"}, True)]
    assert desk.marks == [("facebook", "facebook-42"), ("instagram", "instagram-42"), ("youtube", "yt-42")]
    assert desk.done == {"facebook", "instagram", "youtube"}


def test_a_channel_without_synthetic_voice_sends_no_ai_flag(tmp_path, built):
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path / "off", synthetic_voice=False))
    meta_pub, youtube = Meta(), YouTube()
    run(tmp_path, built, env=LIVE, meta_pub=meta_pub, youtube=youtube, channel=channel)
    assert {call[4] for call in meta_pub.calls} == {False} and youtube.calls[0][4] is False


def test_youtube_gets_the_channels_privacy_and_unlisted_by_default(tmp_path, built):
    youtube = YouTube()
    run(tmp_path, built, env=LIVE, youtube=youtube)
    assert youtube.privacy == "unlisted"
    public = load_channel(CHANNEL_ID, channel_dir(tmp_path / "public", youtube_privacy="public"))
    youtube = YouTube()
    run(tmp_path, built, env=LIVE, youtube=youtube, channel=public)
    assert youtube.privacy == "public"


def test_publish_downloads_the_artifact_again(tmp_path, built):
    before = built[1].downloads
    run(tmp_path, built)
    assert built[1].downloads == before + 1


def test_anything_but_exactly_true_is_a_dry_run_that_posts_and_marks_nothing(tmp_path, built):
    meta_pub, youtube, desk = Meta(), YouTube(), Desk()
    outcome = run(tmp_path, built, env={**SECRETS, "PUBLISH_LIVE": "True"}, meta_pub=meta_pub, youtube=youtube,
                  desk=desk)
    assert outcome.live is False and "PUBLISH_LIVE is not true" in outcome.detail
    assert "would use CH_TEST_META_PAGE_ID" in outcome.detail
    assert meta_pub.calls == youtube.calls == desk.marks == []


def test_publish_live_false_on_the_channel_is_a_dry_run_even_with_the_env_flag_true(tmp_path, built):
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path / "off", publish_live=False))
    meta_pub = Meta()
    outcome = run(tmp_path, built, env=LIVE, meta_pub=meta_pub, channel=channel)
    assert outcome.live is False and "ch-test has publish_live false" in outcome.detail
    assert meta_pub.calls == []


@pytest.mark.parametrize("env", [{}, LIVE], ids=["dry run", "live"])
@pytest.mark.parametrize("changed", [
    {"video.mp4": mp4(seconds=21), "meta.json": meta()},
    {"video.mp4": mp4(), "meta.json": meta(description=f"Other words.{AI_ENDING}")},
    {"evidence.json": evidence(attempts=2)},
], ids=["video", "meta", "evidence"])
def test_a_hash_mismatch_posts_nothing_and_says_so(tmp_path, built, env, changed):
    meta_pub = Meta()
    actions = (FakeActions(evidence=evidence_zip(changed)) if "evidence.json" in changed
               else FakeActions(result=artifact_zip(changed)))
    error = refused(tmp_path, built, "differs from the approved one", env=env, meta_pub=meta_pub, actions=actions)
    assert meta_pub.calls == [] and "nothing was posted" in str(error)


@pytest.mark.parametrize("actions,match", [
    (FakeActions(expired=True), "expired"),
    (FakeActions(result=None), "no longer holds"),
    (FakeActions(evidence=None), "no evidence artifact"),
])
def test_an_expired_or_deleted_artifact_posts_nothing(tmp_path, built, actions, match):
    meta_pub = Meta()
    refused(tmp_path, built, match, env=LIVE, meta_pub=meta_pub, actions=actions)
    assert meta_pub.calls == []


def test_the_text_check_runs_again_before_posting(tmp_path, built):
    meta_pub = Meta()
    refused(tmp_path, built, "title fails the test word rules; nothing was posted", env=LIVE, meta_pub=meta_pub,
            text_check=Words(TITLE))
    assert meta_pub.calls == []


def test_a_partial_post_is_marked_and_a_rerun_posts_only_the_rest(tmp_path, built):
    desk = Desk()
    refused(tmp_path, built, "instagram was not posted", env=LIVE, desk=desk,
            meta_pub=Meta(fail={"instagram": PublishError("refused")}))
    assert desk.marks == [("facebook", "facebook-42")]
    meta_pub, youtube = Meta(), YouTube()
    run(tmp_path, built, env=LIVE, meta_pub=meta_pub, youtube=youtube, desk=desk)
    assert [c[0] for c in meta_pub.calls] == ["instagram"] and len(youtube.calls) == 1


def test_an_unknown_result_is_marked_and_never_retried(tmp_path, built):
    desk = Desk()
    refused(tmp_path, built, "youtube result unknown", env=LIVE, desk=desk,
            youtube=YouTube(fail=PublishUnknown("maybe posted")))
    assert ("youtube", UNKNOWN_POST) in desk.marks
    youtube = YouTube()
    refused(tmp_path, built, "already published", env=LIVE, desk=desk, youtube=youtube)
    assert youtube.calls == []


def test_an_unexpected_crash_while_posting_is_marked_unknown_and_never_retried(tmp_path, built):
    """A publisher bug after the request went out must not read as "not posted" and be posted again."""
    desk = Desk()
    error = refused(tmp_path, built, "youtube result unknown: unexpected AttributeError", env=LIVE, desk=desk,
                    youtube=YouTube(fail=AttributeError("'list' object has no attribute 'get'")))
    assert ("youtube", UNKNOWN_POST) in desk.marks and "list" not in str(error)
    youtube = YouTube()
    refused(tmp_path, built, "already published", env=LIVE, desk=desk, youtube=youtube)
    assert youtube.calls == []


def test_only_narrows_to_the_platforms_asked_for(tmp_path, built):
    meta_pub, youtube, desk = Meta(), YouTube(), Desk()
    run(tmp_path, built, env=LIVE, meta_pub=meta_pub, youtube=youtube, desk=desk, only=["youtube"])
    assert meta_pub.calls == [] and desk.marks == [("youtube", "yt-42")]
    refused(tmp_path, built, "not all still to be posted; choose from: facebook, instagram", env=LIVE, desk=desk,
            only=["youtube"])


@pytest.mark.parametrize("approval,match", [
    (lambda pin: Approval("f" * 64, APPROVER, True), "pins a different video record"),
    (lambda pin: Approval(pin, "UOTHERUSER1", True), "not come from an approver"),
    (lambda pin: Approval(pin, APPROVER, False), "listened to the whole video"),
], ids=["another pin", "not an approver", "not listened"])
def test_the_approval_must_pin_this_record_from_an_approver_who_listened(tmp_path, built, approval, match):
    meta_pub = Meta()
    refused(tmp_path, built, match, env=LIVE, meta_pub=meta_pub, approval=approval(built[2].pin()))
    assert meta_pub.calls == []


def test_an_edited_record_voids_the_approval(tmp_path, built):
    channel, actions, ref = built
    approval = Approval(ref.pin(), APPROVER, True)
    edited = (channel, actions, ref.model_copy(update={"run_id": ref.run_id + 1}))
    refused(tmp_path, edited, "pins a different video record", env=LIVE, approval=approval)


def test_an_issue_channel_takes_its_one_login(tmp_path, built):
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path / "issue",
                                                   approval={"kind": "issue", "approver": "example-owner"}))
    pin = built[2].pin()
    assert run(tmp_path, built, channel=channel, approval=Approval(pin, "example-owner", True)).live is False
    refused(tmp_path, built, "not come from an approver", channel=channel, approval=Approval(pin, APPROVER, True))


def test_a_disabled_channel_posts_nothing(tmp_path, built):
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path / "off", enabled=False))
    refused(tmp_path, built, "is disabled", env=LIVE, channel=channel)


def test_live_with_a_missing_secret_names_it_and_posts_nothing(tmp_path, built):
    meta_pub = Meta()
    error = refused(tmp_path, built, "CH_TEST_YOUTUBE_REFRESH_TOKEN", env={**LIVE, "CH_TEST_YOUTUBE_REFRESH_TOKEN": ""},
                    meta_pub=meta_pub)
    assert meta_pub.calls == [] and isinstance(error, Refused)


def test_the_needed_secrets_are_the_channels_names_only(built):
    names = needed_secrets(built[0], ["facebook", "youtube"])
    assert names == ["CH_TEST_META_PAGE_ID", "CH_TEST_META_PAGE_ACCESS_TOKEN", "CH_TEST_META_IG_BUSINESS_ID",
                     "CH_TEST_YOUTUBE_CLIENT_ID", "CH_TEST_YOUTUBE_CLIENT_SECRET", "CH_TEST_YOUTUBE_REFRESH_TOKEN"]


def test_no_credential_value_reaches_a_refusal(tmp_path, built):
    error = refused(tmp_path, built, "instagram was not posted", env=LIVE,
                    meta_pub=Meta(fail={"instagram": PublishError("refused")}))
    assert not {value for value in SECRETS.values() if value in str(error)}


def test_the_marker_comment_is_read_back_by_the_ledger_with_any_source_word():
    posted = marker_comment("youtube", "p" * 64, "yt-42")
    assert posted.startswith(f"<!-- video-publisher:published platform=youtube pin={'p' * 64} post=yt-42 -->\n")
    unknown = marker_comment("facebook", "p", UNKNOWN_POST, source="other-desk")
    comments = [{"author": BOT, "body": body, "created_at": "2026-12-28T00:00:00+00:00"} for body in (posted, unknown)]
    assert published(comments, BOT) == {"youtube", "facebook"}
    assert published(comments, BOT, include_unknown=False) == {"youtube"}
