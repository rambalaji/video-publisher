"""The build runner against a stub build in the test channel: dispatch, find by run name, wait, fetch, check."""
import hashlib

import pytest

from tests.video_support import (
    BRAND_REPO,
    CHANNEL_ID,
    REQUEST,
    RUN_ID,
    SCRIPT,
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
from video_publisher.build import WAIT_SECONDS, BuildError, run_name, same_bytes, start_build, video_ref
from video_publisher.channel import load_channel
from video_publisher.contract import ContractError
from video_publisher.errors import Refused


def _run(tmp_path, actions=None, posted=(), text_check=no_text_check, request=REQUEST, **channel):
    actions = actions or FakeActions()
    clock = Clock()
    config = load_channel(CHANNEL_ID, channel_dir(tmp_path, **channel))
    run_id, video = start_build(actions, config, list(posted), request, tmp_path / "work", text_check,
                                clock=clock, sleep=clock.sleep)
    return run_id, video, actions, config


def test_a_build_is_dispatched_found_and_checked(tmp_path):
    run_id, video, actions, config = _run(tmp_path, posted=["older"])
    repo, workflow, ref, inputs = actions.dispatched[0]
    assert (repo, workflow, ref) == (BRAND_REPO, "build-video.yml", "main")
    assert inputs == {"channel": CHANNEL_ID, "posted": '["older"]', "request": REQUEST}
    assert run_id == RUN_ID and video.id == "first-video" and video.path.read_bytes() == mp4()
    assert video.evidence_sha256 == hashlib.sha256(evidence()).hexdigest()
    record = video_ref(config, run_id, video)
    assert record.platforms == ["facebook", "instagram", "youtube"] and record.run_id == RUN_ID
    assert same_bytes(record, video)
    assert SCRIPT not in record.model_dump_json()  # the evidence is kept as a hash only


def test_the_run_name_is_agreed_with_the_brand_repos():
    assert run_name("ch-test", "vb-1-1") == "build-video ch-test vb-1-1"


def test_every_refusal_is_one_kind_of_refused():
    assert issubclass(BuildError, Refused) and issubclass(ContractError, Refused)


def test_a_request_that_is_not_a_slug_dispatches_nothing(tmp_path):
    actions = FakeActions()
    with pytest.raises(BuildError, match="not a slug"):
        _run(tmp_path, actions=actions, request="Bad Request")
    assert actions.dispatched == []


def test_a_build_without_evidence_is_refused_when_the_channel_requires_it(tmp_path):
    with pytest.raises(ContractError, match="no evidence artifact; channel ch-test requires one"):
        _run(tmp_path, actions=FakeActions(evidence=None))
    _, video, _, _ = _run(tmp_path / "optional", actions=FakeActions(evidence=None), evidence_required=False)
    assert video.evidence_sha256 is None


def test_evidence_outside_the_contract_is_refused(tmp_path):
    with pytest.raises(ContractError, match="not about video first-video"):
        _run(tmp_path, actions=FakeActions(evidence=evidence_zip({"evidence.json": evidence(id="other")})))


def test_the_run_is_found_by_its_run_name_when_github_returns_no_id(tmp_path):
    run_id, video, _, _ = _run(tmp_path, actions=FakeActions(return_id=False, status_polls=3))
    assert run_id == RUN_ID and video is not None


def test_a_run_with_another_run_name_is_not_used(tmp_path):
    with pytest.raises(BuildError, match="not found"):
        _run(tmp_path, actions=FakeActions(return_id=False, title="build-video ch-test someone-else"))


def test_a_run_shown_before_its_run_name_is_set_is_waited_for(tmp_path):
    """31 Dec: the first read of a just-dispatched run had the bare workflow name, and the build was refused."""
    run_id, video, _, _ = _run(tmp_path, actions=FakeActions(status_polls=2, early_title="build-video"))
    assert run_id == RUN_ID and video is not None


def test_a_finished_run_with_another_run_name_is_refused(tmp_path):
    with pytest.raises(BuildError, match="does not carry this request's run name"):
        _run(tmp_path, actions=FakeActions(title="build-video ch-test someone-else"))


def test_a_run_of_another_workflow_is_refused(tmp_path):
    with pytest.raises(BuildError, match="is not a dispatched"):
        _run(tmp_path, actions=FakeActions(path=".github/workflows/deploy.yml"))


def test_nothing_new_returns_no_video(tmp_path):
    assert _run(tmp_path, actions=FakeActions(result=None))[:2] == (RUN_ID, None)


def test_a_failed_build_is_refused(tmp_path):
    with pytest.raises(BuildError, match="ended failure"):
        _run(tmp_path, actions=FakeActions(result="failure"))


def test_a_build_that_runs_too_long_fails(tmp_path):
    with pytest.raises(BuildError, match=f"within {WAIT_SECONDS // 60} minutes"):
        _run(tmp_path, actions=FakeActions(status_polls=10_000))


def test_the_timeout_can_be_shortened(tmp_path):
    clock = Clock()
    config = load_channel(CHANNEL_ID, channel_dir(tmp_path))
    with pytest.raises(BuildError, match="within 5 minutes"):
        start_build(FakeActions(status_polls=10_000), config, [], REQUEST, tmp_path / "w", no_text_check,
                    timeout_s=300, clock=clock, sleep=clock.sleep)


@pytest.mark.parametrize("actions,match", [
    (FakeActions(expired=True), "expired"),
    (FakeActions(artifact_size=10**9), "over"),
    (FakeActions(artifacts=[{"id": 1, "name": "video", "expired": False, "size_in_bytes": 1}] * 2), "2 video artifacts"),
    (FakeActions(result=artifact_zip({"video.mp4": mp4(1920, 1080), "meta.json": meta()})), "1920x1080"),
])
def test_an_artifact_outside_the_contract_is_refused(tmp_path, actions, match):
    with pytest.raises(ContractError, match=match):
        _run(tmp_path, actions=actions)


def test_an_id_already_on_the_posted_list_is_refused(tmp_path):
    with pytest.raises(ContractError, match="already posted or rejected"):
        _run(tmp_path, posted=["first-video"])


def test_a_video_over_the_channels_max_seconds_is_refused(tmp_path):
    long = FakeActions(result=artifact_zip({"video.mp4": mp4(seconds=61.0), "meta.json": meta()}))
    with pytest.raises(ContractError, match="this channel allows at most 60 s"):
        _run(tmp_path, actions=long, max_seconds=60)
    within = FakeActions(result=artifact_zip({"video.mp4": mp4(seconds=60.0), "meta.json": meta()}))
    assert _run(tmp_path / "ok", actions=within, max_seconds=60)[1] is not None


def test_the_desks_text_check_is_applied_to_the_build(tmp_path):
    words = Words(TITLE)
    with pytest.raises(ContractError, match="title fails the test word rules") as raised:
        _run(tmp_path, text_check=words)
    assert TITLE not in str(raised.value) and len(words.calls) == 1


def test_a_rebuild_with_other_bytes_is_not_the_same(tmp_path):
    _, video, _, config = _run(tmp_path)
    record = video_ref(config, RUN_ID, video)
    assert not same_bytes(record.model_copy(update={"meta_sha256": "c" * 64}), video)


def test_a_youtube_only_channel_takes_a_reel_up_to_180_seconds(tmp_path):
    youtube_only = {"platforms": ["youtube"], "meta_secrets": None}
    at_cap = FakeActions(result=artifact_zip({"video.mp4": mp4(seconds=180.0), "meta.json": meta()}))
    assert _run(tmp_path / "ok", actions=at_cap, max_seconds=180, **youtube_only)[1] is not None
    over = FakeActions(result=artifact_zip({"video.mp4": mp4(seconds=180.5), "meta.json": meta()}))
    with pytest.raises(ContractError, match="it must be 3 to 180 s"):
        _run(tmp_path / "over", actions=over, **youtube_only)


def test_a_channel_with_facebook_or_instagram_refuses_a_reel_over_90_seconds(tmp_path):
    long = FakeActions(result=artifact_zip({"video.mp4": mp4(seconds=120.0), "meta.json": meta()}))
    with pytest.raises(ContractError, match="it must be 3 to 90 s"):
        _run(tmp_path, actions=long)
