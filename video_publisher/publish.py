"""Posts one approved video to its channel's platforms, or says why it will not.

The desk finds the approval its own way and hands in an `Approval`; the desk also reads which platforms are already
marked (`done`, see ledger.published) and writes each marker (`mark`). Before anything is posted: the approval pins
this exact record, comes from an approver the channel allows, and records that the approver listened to the whole
video; and the build's `video` artifact is downloaded again from the approved run, passes the whole contract again
and matches every approved hash. A mismatch or an expired or deleted artifact posts nothing and says so.

It is a dry run unless the channel's publish_live is true AND env PUBLISH_LIVE is exactly "true" (each desk maps its
own variable into PUBLISH_LIVE). `mark(platform, post)` is called once per platform as soon as it answers; an unknown
result is marked UNKNOWN_POST and never retried. Closing the item, the Slack or issue reply and the workflow's secret
mapping stay with the desk. Messages hold ids and hashes only."""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from video_publisher.actions import Actions
from video_publisher.build import fetch_video
from video_publisher.channel import ChannelConfig
from video_publisher.contract import ContractError, TextCheck, Video, VideoRef
from video_publisher.errors import Refused
from video_publisher.ledger import UNKNOWN_POST, published_marker
from video_publisher.platforms import ALL_PLATFORMS, YOUTUBE, YOUTUBE_UNLISTED
from video_publisher.publishing import PublishError, PublishUnknown

__all__ = ["UNKNOWN_POST", "Approval", "Outcome", "PublishRefused", "marker_comment", "needed_secrets",
           "publish_approved", "secret_fields", "targets"]

ENV_LIVE = "PUBLISH_LIVE"
MARKER_SOURCE = "video-publisher"  # the default marker word; a desk with older markers passes its own
LIVE_VALUE = "true"  # exactly this; anything else (unset, "True", "1") is a dry run


class PublishRefused(Refused):
    """Nothing (more) was posted. The message names what is wrong and never carries a credential."""


@dataclass(frozen=True)
class Approval:
    pin: str  # the VideoRef.pin() the approver decided on
    approver: str  # a Slack user id or a GitHub login, as the channel's approval kind expects
    listened: bool  # the approver recorded watching the whole video


@dataclass(frozen=True)
class Outcome:
    channel: str
    pin: str
    live: bool
    detail: str
    targets: tuple[str, ...]  # every platform this record posts to; the desk closes the item once all are marked


class MetaReelPublisher(Protocol):
    def publish(self, platform: str, reel: Path, caption: str, credentials: Mapping[str, str],
                synthetic: bool = False) -> str:
        """Posts the reel to one platform with this caption; returns the post id. Raises PublishError on failure."""


class VideoPublisher(Protocol):
    def publish(self, reel: Path, title: str, description: str, credentials: Mapping[str, str],
                synthetic: bool = False, privacy: str = YOUTUBE_UNLISTED) -> str:
        """Uploads the reel with this title and description at this privacy (unlisted or public); returns the video
        id. Raises PublishError on failure."""


def marker_comment(platform: str, pin: str, result: str, source: str = MARKER_SOURCE) -> str:
    """The whole comment a desk's `mark` writes: the marker line (ledger.published_marker) and one line of text."""
    if result == UNKNOWN_POST:
        note = f"{platform}: result unknown. It will not be retried; remove this comment to allow a retry."
    else:
        note = f"Published to {platform}."
    return f"{published_marker(source, platform, pin, result)}\n{note}"


def secret_fields(channel: ChannelConfig, platform: str) -> dict[str, str]:
    """{credential field: env var NAME} for one platform of this channel."""
    secrets = channel.youtube_secrets if platform == YOUTUBE else channel.meta_secrets
    return secrets.model_dump()


def needed_secrets(channel: ChannelConfig, platforms: Sequence[str]) -> list[str]:
    """The env var NAMES these platforms' posting needs, in order, once each."""
    return list(dict.fromkeys(name for p in platforms for name in secret_fields(channel, p).values()))


def targets(channel: ChannelConfig, ref: VideoRef) -> list[str]:
    """The platforms this record posts to: those on the record that the channel still lists."""
    return [p for p in ALL_PLATFORMS if p in ref.platforms and p in channel.platforms]


def _check(channel: ChannelConfig, ref: VideoRef, approval: Approval) -> None:
    if not channel.enabled:
        raise PublishRefused(f"channel {channel.id} is disabled")
    if ref.channel != channel.id:
        raise PublishRefused(f"the video record belongs to channel {ref.channel}, not {channel.id}")
    if not channel.approval.allows(approval.approver):
        raise PublishRefused("the approval did not come from an approver of this channel")
    if approval.pin != ref.pin():
        raise PublishRefused("the approval pins a different video record; ask for a fresh card")
    if not approval.listened:
        raise PublishRefused("the approval does not record that the approver listened to the whole video")


def _narrowed(remaining: list[str], only: Sequence[str]) -> list[str]:
    if not only:
        return remaining
    if not set(only) <= set(remaining):
        raise PublishRefused(f"the requested platforms are not all still to be posted; choose from: {', '.join(remaining)}")
    return [p for p in remaining if p in only]


def _approved_video(actions: Actions, channel: ChannelConfig, ref: VideoRef, workdir: Path,
                    text_check: TextCheck) -> Video:
    """The approved run's artifact again, through the whole contract, byte for byte what was approved."""
    try:
        video = fetch_video(actions, channel, ref.run_id, workdir, text_check)
    except ContractError as exc:
        raise PublishRefused(f"the approved video cannot be posted: {exc}; nothing was posted") from None
    except RuntimeError as exc:
        raise PublishRefused(f"the approved video could not be downloaded ({exc}); nothing was posted") from None
    if video is None:
        raise PublishRefused(f"build run {ref.run_id} no longer holds the {ref.video_id} video (expired or deleted); "
                             "nothing was posted")
    if video.video_sha256 != ref.video_sha256:
        raise PublishRefused(f"video.mp4 differs from the approved one (sha256 {video.video_sha256}); nothing was posted")
    if video.meta_sha256 != ref.meta_sha256:
        raise PublishRefused(f"meta.json differs from the approved one (sha256 {video.meta_sha256}); nothing was posted")
    if video.evidence_sha256 != ref.evidence_sha256:
        raise PublishRefused(f"evidence.json differs from the approved one (sha256 {video.evidence_sha256 or 'none'}); "
                             "nothing was posted")
    if video.id != ref.video_id:
        raise PublishRefused("the downloaded video has another id; nothing was posted")
    return video


def _sender(platform: str, meta: MetaReelPublisher | None, youtube: VideoPublisher | None, video: Video,
            credentials: Mapping[str, str], channel: ChannelConfig) -> Callable[[], str]:
    """The one call that posts to this platform, with the words the approver saw."""
    publisher = youtube if platform == YOUTUBE else meta
    if publisher is None:
        raise PublishRefused(f"no {platform} publisher was given; nothing more was posted")
    synthetic = channel.synthetic_voice
    if platform == YOUTUBE:
        return lambda: youtube.publish(video.path, video.title, video.description, credentials, synthetic=synthetic,
                                       privacy=channel.youtube_privacy)
    return lambda: meta.publish(platform, video.path, video.description, credentials, synthetic=synthetic)


def _post(platform: str, send: Callable[[], str], mark: Callable[[str, str], None]) -> str:
    """Posts one platform and marks it straight away, so a later failure cannot cause a repost."""
    try:
        post_id = send()
    except PublishUnknown as exc:
        mark(platform, UNKNOWN_POST)
        raise PublishRefused(f"{platform} result unknown: {exc}") from None
    except PublishError as exc:
        raise PublishRefused(f"{platform} was not posted: {exc}") from None
    except Exception as exc:  # noqa: BLE001  a publisher bug after the request went out: never retry it
        mark(platform, UNKNOWN_POST)
        raise PublishRefused(f"{platform} result unknown: unexpected {type(exc).__name__}") from None
    mark(platform, post_id)
    return f"{platform}={post_id}"


def publish_approved(actions: Actions, channel: ChannelConfig, ref: VideoRef, approval: Approval,
                     env: Mapping[str, str], *, youtube: VideoPublisher | None, meta: MetaReelPublisher | None,
                     workdir: Path, text_check: TextCheck, done: set[str], mark: Callable[[str, str], None],
                     only: Sequence[str] = ()) -> Outcome:
    """Raises PublishRefused when nothing (more) was posted. `only`: post just these of the remaining platforms."""
    _check(channel, ref, approval)
    pin = ref.pin()
    every = targets(channel, ref)
    if not every:
        raise PublishRefused(f"none of the record's platforms is configured for {channel.id}")
    remaining = [p for p in every if p not in done]
    if not remaining:
        raise PublishRefused("the video is already published")
    platforms = _narrowed(remaining, only)
    video = _approved_video(actions, channel, ref, workdir, text_check)
    env_live = env.get(ENV_LIVE, "") == LIVE_VALUE
    if not (env_live and channel.publish_live):
        names = ", ".join(needed_secrets(channel, platforms))
        why = f"channel {channel.id} has publish_live false" if env_live else f"{ENV_LIVE} is not {LIVE_VALUE}"
        return Outcome(channel.id, pin, False, f"dry run ({why}); would use {names}", tuple(every))
    missing = sorted(name for name in needed_secrets(channel, platforms) if not env.get(name))
    if missing:
        raise PublishRefused(f"live publish for {channel.id} needs secrets that are not set: {', '.join(missing)}")
    posted = []
    for platform in platforms:
        credentials = {field: env[name] for field, name in secret_fields(channel, platform).items()}
        send = _sender(platform, meta, youtube, video, credentials, channel)
        posted.append(_post(platform, send, mark))
    return Outcome(channel.id, pin, True, "published " + " ".join(posted), tuple(every))
