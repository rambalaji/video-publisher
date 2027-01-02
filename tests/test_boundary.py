"""Boundary: no title, description or evidence script reaches a record, a marker, an outcome, a refusal, stdout,
stderr or a log line, across build -> approve -> publish, refusals included. The title and description do reach the
platforms, so the test cannot pass by never using them."""
import json
import logging

import pytest

from tests.video_support import (
    AI_ENDING,
    APPROVER,
    CHANNEL_ID,
    DESCRIPTION_WORDS,
    REQUEST,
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
from video_publisher.build import start_build, video_ref
from video_publisher.channel import load_channel
from video_publisher.contract import ContractError, parse_meta, ref_body
from video_publisher.errors import Refused
from video_publisher.publish import Approval, marker_comment, publish_approved
from video_publisher.publishing import PublishError

SENTINELS = (TITLE, DESCRIPTION_WORDS, SCRIPT)
LIVE = {"CH_TEST_META_PAGE_ID": "p", "CH_TEST_META_PAGE_ACCESS_TOKEN": "t", "CH_TEST_META_IG_BUSINESS_ID": "i",
        "CH_TEST_YOUTUBE_CLIENT_ID": "c", "CH_TEST_YOUTUBE_CLIENT_SECRET": "s", "CH_TEST_YOUTUBE_REFRESH_TOKEN": "r",
        "PUBLISH_LIVE": "true"}


class Platforms:
    """Both publishers; the first Instagram call fails with an error, as a platform might."""

    def __init__(self):
        self.seen, self.failed = [], False

    def publish(self, *args, synthetic=False, privacy="unlisted"):
        self.seen.append(json.dumps([str(a) for a in args]))
        if args[0] == "instagram" and not self.failed:
            self.failed = True
            raise PublishError("instagram refused")
        return "post-1"


def _assert_clean(text: str, where: str):
    for sentinel in SENTINELS:
        assert sentinel not in text, f"{sentinel!r} reached {where}"


@pytest.mark.parametrize("live", [False, True], ids=["dry run", "live"])
def test_no_words_reach_a_record_marker_outcome_refusal_or_log(tmp_path, capsys, caplog, live):
    caplog.set_level(logging.DEBUG)
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path))
    actions, clock, platforms = FakeActions(), Clock(), Platforms()
    run_id, video = start_build(actions, channel, [], REQUEST, tmp_path / "b", no_text_check, clock=clock,
                                sleep=clock.sleep)
    ref = video_ref(channel, run_id, video)
    written = [ref_body(ref)]
    marks: list[tuple[str, str]] = []

    def mark(platform, post):
        marks.append((platform, post))
        written.append(marker_comment(platform, ref.pin(), post))

    env = LIVE if live else {**LIVE, "PUBLISH_LIVE": "false"}
    changed_meta = FakeActions(result=artifact_zip({"video.mp4": mp4(), "meta.json": meta(
        description=f"Changed words.{AI_ENDING}")}))
    changed_evidence = FakeActions(evidence=evidence_zip({"evidence.json": evidence(script=f"{SCRIPT} changed")}))
    for attempt in (actions, actions, changed_meta, changed_evidence):  # live: a failure, a rerun, two mismatches
        try:
            outcome = publish_approved(attempt, channel, ref, Approval(ref.pin(), APPROVER, True), env,
                                       youtube=platforms, meta=platforms, workdir=tmp_path / "p",
                                       text_check=no_text_check, done={p for p, _ in marks}, mark=mark)
            written.append(repr(outcome))
        except Refused as exc:
            written.append(f"REFUSED: {exc}")

    output = capsys.readouterr()
    _assert_clean("\n".join(written), "a record, marker, outcome or refusal")
    _assert_clean(output.out + output.err, "stdout or stderr")
    _assert_clean("\n".join(r.getMessage() for r in caplog.records), "a log line")
    _assert_clean(repr(video), "the video's repr")
    if live:
        assert any(TITLE in seen for seen in platforms.seen)  # positive control: the words did flow
        assert any(DESCRIPTION_WORDS in seen for seen in platforms.seen)
        assert {p for p, _ in marks} == {"facebook", "instagram", "youtube"}


@pytest.mark.parametrize("words", [
    {"title": "A banned SENTINEL-TITLE-q7x"},
    {"description": "SENTINEL-DESCRIPTION-k2v banned"},
    {"title": "SENTINEL-TITLE-q7x " + "x" * 100},
    {"description": "SENTINEL-DESCRIPTION-k2v <b>"},
])
def test_a_refused_build_never_quotes_the_words(tmp_path, words):
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path))
    actions = FakeActions(result=artifact_zip({"video.mp4": mp4(), "meta.json": meta(**words)}))
    clock = Clock()
    with pytest.raises(ContractError) as raised:
        start_build(actions, channel, [], REQUEST, tmp_path / "w", Words("banned"), clock=clock, sleep=clock.sleep)
    assert "SENTINEL" not in str(raised.value)


def test_contract_errors_carry_no_file_content():
    with pytest.raises(ContractError) as caught:
        parse_meta(json.dumps({"id": "SENTINEL BAD ID", "title": TITLE, "description": DESCRIPTION_WORDS}).encode())
    assert "SENTINEL" not in str(caught.value)
