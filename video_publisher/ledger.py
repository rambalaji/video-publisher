"""What a channel has posted, rejected and has waiting, derived from its desk issues on every run (nothing else is
stored). The desk reads the issues (labelled `source:video` and `project:<channel>`) and hands them in as
`{number, labels, state, body, comments}`, each comment `{author, body, created_at}`.

- posted: every platform on the record has a bot publish marker (posted, or unknown and never retried);
- rejected: the approver rejected it (state:rejected);
- closed by hand without every marker: counted with the posted, so nothing closed by hand is ever posted again;
- otherwise pending (waiting for approval, or only partly posted).

The posted list handed to a build is every id but the pending ones. A week is Monday to Sunday, NZ time; a video
counts in the week of its first publish marker, once however many platforms it reached. An item that cannot be read
fails the run: dropping it from the posted list could get a video posted twice.

The publish marker is one comment per platform, written by the bot as soon as that platform answers:
`<!-- <source>:published platform=<platform> pin=<pin> post=<post id or unknown> -->` and a line of text. `<source>` is
the desk's own word; any word is read. A marker naming no platform blocks them all."""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from zoneinfo import ZoneInfo

from video_publisher.channel import ChannelConfig
from video_publisher.contract import ContractError, VideoRef, parse_ref
from video_publisher.errors import Refused
from video_publisher.platforms import ALL_PLATFORMS

VIDEO_LABEL = "source:video"
PROJECT_LABEL_PREFIX = "project:"
STATE_LABEL_PREFIX = "state:"
REJECTED_LABEL = f"{STATE_LABEL_PREFIX}rejected"
CLOSED_STATE = "closed"
NZ_ZONE = ZoneInfo("Pacific/Auckland")
WEEK_DAYS = 7
PUBLISHED_MARKER = re.compile(r"<!-- [a-z][a-z0-9-]*:published\b")
PUBLISHED_PLATFORM = re.compile(r"platform=([a-z]+)")
SOURCE_WORD = re.compile(r"^[a-z][a-z0-9-]*$")
UNKNOWN_POST = "unknown"


class LedgerError(Refused):
    """A channel's items could not be read, so its posted list is unknown and no build may start."""


class Status(str, Enum):
    POSTED = "posted"
    REJECTED = "rejected"
    CLOSED = "closed"
    PENDING = "pending"


@dataclass(frozen=True)
class Entry:
    issue: int
    ref: VideoRef
    status: Status
    first_posted: datetime | None  # the first publish marker, or None if nothing reached any platform


def published_marker(source: str, platform: str, pin: str, post_id: str) -> str:
    """The marker's first line (see the module doc). `post_id` is the platform's id, or UNKNOWN_POST."""
    if not SOURCE_WORD.match(source):
        raise ValueError("the marker source must be one lowercase word")
    return f"<!-- {source}:published platform={platform} pin={pin} post={post_id} -->"


def published(comments: list[dict], bot: str, *, include_unknown: bool = True) -> set[str]:
    """Platforms the bot has marked as posted (or, unless include_unknown is false, as unknown)."""
    done: set[str] = set()
    for comment in comments:
        body = comment["body"]
        if comment["author"] != bot or not PUBLISHED_MARKER.search(body):
            continue
        if not include_unknown and f"post={UNKNOWN_POST} " in body:
            continue
        found = PUBLISHED_PLATFORM.search(body)
        done |= {found.group(1)} if found else set(ALL_PLATFORMS)
    return done


def _first_marker(comments: list[dict], bot: str) -> datetime | None:
    times = [datetime.fromisoformat(c["created_at"]) for c in comments
             if c["author"] == bot and published([c], bot)]
    return min(times, default=None)


def entries(issues: list[dict], channel: ChannelConfig, bot: str) -> list[Entry]:
    """One entry per issue; other keys in the dicts (title, comment ids) are ignored."""
    found = []
    for issue in issues:
        try:
            ref = parse_ref(issue["body"], channel.id)
        except ContractError as exc:
            raise LedgerError(f"video item #{issue['number']} cannot be read ({exc}); fix it before any build") from None
        comments = issue["comments"]
        targets = {p for p in ALL_PLATFORMS if p in ref.platforms}
        if REJECTED_LABEL in issue["labels"]:
            status = Status.REJECTED
        elif targets <= published(comments, bot):
            status = Status.POSTED
        elif issue["state"] == CLOSED_STATE:
            status = Status.CLOSED
        else:
            status = Status.PENDING
        found.append(Entry(issue["number"], ref, status, _first_marker(comments, bot)))
    return found


def posted_ids(found: list[Entry]) -> list[str]:
    """The list each build gets: ids it must not return again."""
    return sorted({e.ref.video_id for e in found if e.status is not Status.PENDING})


def pending(found: list[Entry]) -> list[Entry]:
    return [e for e in found if e.status is Status.PENDING]


def week_start(now: datetime) -> datetime:
    """Monday 00:00 NZ of the week `now` falls in."""
    local = now.astimezone(NZ_ZONE)
    return (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def posted_this_week(found: list[Entry], now: datetime) -> int:
    start = week_start(now)
    end = start + timedelta(days=WEEK_DAYS)
    return len({e.ref.video_id for e in found if e.first_posted and start <= e.first_posted.astimezone(NZ_ZONE) < end})


def skip_reason(found: list[Entry], channel: ChannelConfig, now: datetime) -> str:
    """Why no build starts now, or "": disabled, a video waiting, or this week's videos posted."""
    if not channel.enabled:
        return "disabled"
    if waiting := pending(found):
        return f"video {waiting[0].ref.video_id} (#{waiting[0].issue}) is waiting; one at a time"
    if (count := posted_this_week(found, now)) >= channel.videos_per_week:
        return f"{count} of {channel.videos_per_week} videos posted this week"
    return ""
