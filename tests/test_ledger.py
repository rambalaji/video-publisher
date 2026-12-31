"""The ledger: posted list, pending items and the NZ weekly count, from desk-supplied issue dicts."""
import json
from datetime import datetime

import pytest

from tests.video_support import BOT, CHANNEL_ID, channel_dir, channel_yaml, issue, marker_comment
from video_publisher.channel import ChannelConfig, load_channel
from video_publisher.contract import VideoRef
from video_publisher.errors import Refused
from video_publisher.ledger import (
    NZ_ZONE,
    LedgerError,
    Status,
    entries,
    pending,
    posted_ids,
    posted_this_week,
    published,
    published_marker,
    skip_reason,
    week_start,
)

EVERY = ("facebook", "instagram", "youtube")
MONDAY = datetime(2026, 12, 28, 9, 0, tzinfo=NZ_ZONE)
CONFIG = ChannelConfig.model_validate(json.loads(channel_yaml()))


def _ref(video_id="old-video"):
    return VideoRef(schema_version=1, channel=CHANNEL_ID, video_id=video_id, run_id=1, video_sha256="a" * 64,
                    meta_sha256="b" * 64, platforms=list(EVERY), evidence_sha256="a" * 64)


def _item(number, video_id, *, state="open", label="state:approved", posted=(), when="2026-12-28T00:00:00+00:00"):
    return issue(number, _ref(video_id), labels=["source:video", f"project:{CHANNEL_ID}", label], state=state,
                 comments=[marker_comment(p, when=when) for p in posted])


def test_the_posted_list_holds_posted_rejected_and_closed_ids_but_not_pending_ones():
    items = [_item(1, "posted", state="closed", posted=EVERY),
             _item(2, "rejected", state="closed", label="state:rejected"),
             _item(3, "closed-by-hand", state="closed", posted=("facebook",)),
             _item(4, "partly", posted=("facebook",))]
    found = entries(items, CONFIG, BOT)
    assert [e.status for e in found] == [Status.POSTED, Status.REJECTED, Status.CLOSED, Status.PENDING]
    assert posted_ids(found) == ["closed-by-hand", "posted", "rejected"]
    assert [e.issue for e in pending(found)] == [4]


def test_a_marker_from_someone_else_does_not_count():
    item = issue(1, _ref(), comments=[marker_comment(p, author="someone") for p in EVERY])
    assert entries([item], CONFIG, BOT)[0].status is Status.PENDING


def test_an_unknown_result_counts_as_posted_but_not_as_really_posted():
    comments = [marker_comment("facebook"), marker_comment("youtube", post="unknown")]
    assert published(comments, BOT) == {"facebook", "youtube"}
    assert published(comments, BOT, include_unknown=False) == {"facebook"}


def test_a_marker_naming_no_platform_blocks_them_all():
    comments = [{"author": BOT, "body": "<!-- any-desk:published pin=x post=1 -->", "created_at": "2026-12-28T00:00Z"}]
    assert published(comments, BOT) == set(EVERY)


def test_markers_from_any_source_word_are_read_and_the_written_format_is_exact():
    assert published_marker("desk", "youtube", "p" * 4, "v1") == "<!-- desk:published platform=youtube pin=pppp post=v1 -->"
    old = [{"author": BOT, "body": "<!-- other-desk:published platform=instagram pin=x post=9 -->\nPublished.",
            "created_at": "2026-12-28T00:00:00+00:00"}]
    assert published(old, BOT) == {"instagram"}
    with pytest.raises(ValueError, match="one lowercase word"):
        published_marker("Two Words", "youtube", "p", "v")


def test_an_unreadable_item_stops_the_run():
    bad = {"number": 1, "labels": [], "state": "open", "body": "x", "comments": []}
    with pytest.raises(LedgerError, match="#1 cannot be read") as raised:
        entries([bad], CONFIG, BOT)
    assert isinstance(raised.value, Refused)


@pytest.mark.parametrize("now,blocked", [
    (datetime(2027, 1, 3, 23, 59, tzinfo=NZ_ZONE), True),  # Sunday, same NZ week
    (datetime(2027, 1, 4, 0, 0, tzinfo=NZ_ZONE), False),  # Monday: a new week
])
def test_the_weekly_cap_counts_monday_to_sunday_nz(tmp_path, now, blocked):
    items = [_item(1, "one", state="closed", posted=EVERY, when="2026-12-28T00:00:00+13:00"),  # Mon
             _item(2, "two", state="closed", posted=EVERY, when="2027-01-01T10:00:00+13:00")]  # Fri
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path))
    reason = skip_reason(entries(items, CONFIG, BOT), channel, now)
    assert (reason == "2 of 2 videos posted this week") is blocked
    assert (reason == "") is not blocked


def test_a_video_on_several_platforms_counts_once():
    found = entries([_item(1, "one", state="closed", posted=EVERY)], CONFIG, BOT)
    assert posted_this_week(found, MONDAY) == 1


def test_a_waiting_video_and_a_disabled_channel_start_no_build(tmp_path):
    channel = load_channel(CHANNEL_ID, channel_dir(tmp_path))
    waiting = entries([_item(1, "partly", posted=("facebook",))], CONFIG, BOT)
    assert skip_reason(waiting, channel, MONDAY) == "video partly (#1) is waiting; one at a time"
    off = load_channel(CHANNEL_ID, channel_dir(tmp_path / "off", enabled=False))
    assert skip_reason([], off, MONDAY) == "disabled"
    assert skip_reason([], channel, MONDAY) == ""


def test_the_week_starts_on_monday_midnight_nz():
    assert week_start(datetime(2027, 1, 3, 23, 59, tzinfo=NZ_ZONE)) == datetime(2026, 12, 28, tzinfo=NZ_ZONE)


def test_extra_keys_a_desk_reads_are_ignored():
    item = {**_item(1, "one", state="closed", posted=EVERY), "title": "video ch-test one"}
    item["comments"] = [{**c, "id": 7, "association": "NONE"} for c in item["comments"]]
    assert entries([item], CONFIG, BOT)[0].status is Status.POSTED
