"""Channel config: neutral id, per-channel secret names, no default AI disclosure, a typed approval target."""
import json

import pytest
from pydantic import ValidationError

from tests.video_support import APPROVER, CHANNEL, CHANNEL_ID, channel_dir, channel_yaml
from video_publisher.channel import ChannelConfig, IssueApproval, SlackApproval, channel_ids, load_channel

ISSUE = {"kind": "issue", "approver": "example-owner"}
APP = {"app_id": "CH_TEST_APP_ID", "private_key": "CH_TEST_APP_PRIVATE_KEY"}


def _config(**overrides):
    return ChannelConfig.model_validate(json.loads(channel_yaml(**overrides)))


def test_a_channel_file_loads_and_other_yaml_is_not_a_channel(tmp_path):
    directory = channel_dir(tmp_path)
    (directory / "project-a.yaml").write_text("kind: something-else\n")
    assert channel_ids(directory) == [CHANNEL_ID]
    channel = load_channel(CHANNEL_ID, directory)
    assert channel.enabled is True and channel.synthetic_voice is True and channel.videos_per_week == 2


@pytest.mark.parametrize("key", ["synthetic_voice", "evidence_required", "pipeline", "approval"])
def test_these_settings_have_no_default(key):
    raw = json.loads(channel_yaml())
    del raw[key]
    with pytest.raises(ValidationError, match=key):
        ChannelConfig.model_validate(raw)


@pytest.mark.parametrize("overrides,why", [
    ({"id": "brand"}, "pattern"),
    ({"id": "ch-A"}, "pattern"),
    ({"claims_pack": "../packs/x"}, "pattern"),
    ({"pipeline": "teaching"}, "pipeline"),
    ({"platforms": ["youtube", "youtube"]}, "twice"),
    ({"youtube_secrets": None}, "youtube_secrets is missing"),
    ({"meta_secrets": None}, "meta_secrets is missing"),
    ({"meta_secrets": {"page_id": "META_PAGE_ID", "page_access_token": "CH_TEST_T", "ig_business_id": "CH_TEST_I"}},
     "must start with CH_TEST_"),
    ({"brand_repo": "REPLACEME/x"}, "placeholder"),
    ({"approval": {"kind": "slack", "channel_id": "CREPLACEME", "approvers": ["UREPLACEME"]}}, "placeholders"),
    ({"approval": {"kind": "issue", "approver": "REPLACEME"}}, "placeholders"),
    ({"videos_per_week": 0}, "greater than 0"),
    ({"extra": 1}, "Extra inputs"),
    ({"youtube_privacy": "private"}, "youtube_privacy"),
    ({"youtube_privacy": "Public"}, "youtube_privacy"),
    ({"platforms": ["facebook"], "youtube_privacy": "public"}, "platforms has no youtube"),
    ({"slack": {"channel_id": CHANNEL, "approvers": [APPROVER]}}, "Extra inputs"),  # the old block is gone
])
def test_bad_channel_config_fails_loudly(overrides, why):
    with pytest.raises(ValidationError, match=why):
        _config(**overrides)


def test_placeholders_are_allowed_while_switched_off():
    off = _config(enabled=False, brand_repo="REPLACEME/x", approval={"kind": "issue", "approver": "REPLACEME"})
    assert off.enabled is False


def test_a_file_named_for_another_channel_is_refused(tmp_path):
    directory = channel_dir(tmp_path)
    (directory / "ch-other.yaml").write_text(channel_yaml())
    with pytest.raises(ValueError, match="does not match"):
        load_channel("ch-other", directory)


def test_a_value_shaped_like_a_secret_is_refused():
    with pytest.raises(ValidationError, match="looks like a secret"):
        _config(ops_repo="example/ghp_x")


# --- the approval target -------------------------------------------------------------------------------------------

def test_a_slack_approval_names_its_channel_and_approvers():
    channel = _config()
    assert isinstance(channel.approval, SlackApproval)
    assert channel.approval_channel([]) == CHANNEL
    assert channel.approval.allows(APPROVER) and not channel.approval.allows("UOTHERUSER1")


def test_an_issue_approval_names_one_github_login():
    channel = _config(approval=ISSUE)
    assert isinstance(channel.approval, IssueApproval)
    assert channel.approval.allows("example-owner") and not channel.approval.allows("someone-else")
    with pytest.raises(TypeError, match="approved by issue"):
        channel.approval_channel([])


@pytest.mark.parametrize("approval,why", [
    ({"kind": "email", "address": "x"}, "does not match any of the expected tags"),
    ({"kind": "issue"}, "approver"),
    ({"kind": "issue", "approver": "has space"}, "pattern"),
    ({"kind": "issue", "approver": "a" * 40}, "pattern"),
    ({"kind": "issue", "approver": "x", "approvers": ["y"]}, "Extra inputs"),
    ({"kind": "slack", "channel_id": CHANNEL, "approvers": []}, "at least 1"),
    ({"kind": "slack", "channel_id": "not-a-channel", "approvers": [APPROVER]}, "pattern"),
])
def test_a_bad_approval_target_fails_loudly(approval, why):
    with pytest.raises(ValidationError, match=why):
        _config(approval=approval)


# --- per-channel video settings: claims pack, publish_live, max_seconds, app_secrets ------------------------------

def test_youtube_privacy_defaults_to_unlisted_and_may_be_public():
    assert _config().youtube_privacy == "unlisted"
    assert _config(youtube_privacy="public").youtube_privacy == "public"


def test_the_claims_pack_is_a_free_name_the_desk_resolves():
    assert _config(pipeline="learning", claims_pack="any-pack").claims_pack == "any-pack"


def test_publish_live_defaults_to_off():
    raw = json.loads(channel_yaml())
    del raw["publish_live"]
    assert ChannelConfig.model_validate(raw).publish_live is False


@pytest.mark.parametrize("seconds,why", [(0, "greater than 0"), (-5, "greater than 0"), (91, "only tighten"),
                                         (180, "only tighten"), ("sixty", "integer")])
def test_a_bad_max_seconds_fails_loudly(seconds, why):
    with pytest.raises(ValidationError, match=why):
        _config(max_seconds=seconds)


def test_max_seconds_is_optional_and_may_equal_the_platforms_limit():
    assert _config().max_seconds is None and _config(max_seconds=90).max_seconds == 90


def test_app_secrets_are_names_with_the_channel_prefix():
    assert _config(app_secrets=APP).app_secrets.model_dump() == APP


@pytest.mark.parametrize("app,why", [
    ({"app_id": "OPS_APP_ID", "private_key": "CH_TEST_APP_PRIVATE_KEY"}, "OPS_APP_ID must start with CH_TEST_"),
    ({"app_id": "CH_TEST_APP_ID", "private_key": "CH_02_APP_PRIVATE_KEY"}, "CH_02_APP_PRIVATE_KEY must start with CH_TEST_"),
    ({"app_id": "CH_TEST_APP_ID"}, "private_key"),
    ({"private_key": "CH_TEST_APP_PRIVATE_KEY"}, "app_id"),
    ({"app_id": "", "private_key": "CH_TEST_APP_PRIVATE_KEY"}, "app_id"),
    ({"app_id": "ch_test_app_id", "private_key": "CH_TEST_APP_PRIVATE_KEY"}, "pattern"),
    ({**APP, "installation_id": "CH_TEST_X"}, "Extra inputs"),
    ({"app_id": "CH_TEST_APP_ID", "private_key": "-----BEGIN RSA PRIVATE KEY-----"}, "pattern"),
])
def test_bad_app_secrets_fail_loudly(app, why):
    with pytest.raises(ValidationError, match=why):
        _config(app_secrets=app)


def test_a_youtube_only_channel_may_allow_up_to_180_seconds():
    youtube_only = {"platforms": ["youtube"], "meta_secrets": None}
    assert _config(**youtube_only, max_seconds=180).max_seconds == 180
    with pytest.raises(ValidationError, match="over the 180 s"):
        _config(**youtube_only, max_seconds=181)


def test_a_channel_with_facebook_or_instagram_stays_at_90_seconds():
    with pytest.raises(ValidationError, match="over the 90 s"):
        _config(platforms=["youtube", "instagram"], max_seconds=120)
