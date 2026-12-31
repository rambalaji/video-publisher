"""Starts one channel's build in its brand repo and checks what comes back. Opens no card: the desk does that.

The build gets the posted list and a request id shown in its run name, which is how the run is found when GitHub does
not return its id. The `video` artifact (and `evidence`, when there is one) is taken from that run only and checked
against the contract. Nothing new returns None; a failed, unfound or overdue build and anything outside the contract
raise. Messages hold ids and hashes only."""
import json
import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from video_publisher.actions import Actions
from video_publisher.channel import ChannelConfig
from video_publisher.contract import (
    ARTIFACT_NAME,
    EVIDENCE_ARTIFACT,
    MAX_ARTIFACT_BYTES,
    MAX_EVIDENCE_ARTIFACT_BYTES,
    ContractError,
    TextCheck,
    Video,
    VideoRef,
    read_artifact,
    read_evidence,
)
from video_publisher.errors import Refused
from video_publisher.platforms import ALL_PLATFORMS, reel_max_seconds

WORKFLOW = "build-video.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW}"
POLL_SECONDS = 30
WAIT_SECONDS = 45 * 60  # draft plus render; the build job's own timeout is 60 minutes
REQUEST = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SUCCESS = "success"
COMPLETED = "completed"
ZIP_NAME = "video.zip"
EVIDENCE_ZIP_NAME = "evidence.zip"


class BuildError(Refused):
    """The build failed, was not found, ran too long, or returned something outside the contract."""


def run_name(channel_id: str, request: str) -> str:
    """The build's run name, agreed with the brand repos: `build-video <channel> <request>`."""
    return f"build-video {channel_id} {request}"


def _checked_run(row: dict, repo: str, title: str) -> dict:
    """The run is this repo's build-video, started by a dispatch, with our run name; anything else is refused.
    GitHub can show a just-dispatched run before its run-name is set (the bare workflow name, seen 31 Dec), so the
    name is only held against a finished run; a run is never used before it has finished."""
    if row["repository"] != repo or row["path"] != WORKFLOW_PATH or row["event"] != "workflow_dispatch":
        raise BuildError(f"run {row['id']} is not a dispatched {WORKFLOW_PATH} run in {repo}")
    if row["status"] == COMPLETED and row["display_title"] != title:
        raise BuildError(f"run {row['id']} does not carry this request's run name")
    return row


def _find_run(actions: Actions, repo: str, title: str, started: str, deadline: float,
              clock: Callable[[], float], sleep: Callable[[float], None]) -> int:
    while True:
        matches = [row for row in actions.runs(repo, WORKFLOW, started) if row["display_title"] == title]
        if len(matches) > 1:
            raise BuildError(f"{len(matches)} runs carry this request's run name; refusing to guess")
        if matches:
            return matches[0]["id"]
        if clock() >= deadline:
            raise BuildError("the dispatched build run was not found")
        sleep(POLL_SECONDS)


def _wait(actions: Actions, repo: str, run_id: int, title: str, deadline: float, timeout_s: int,
          clock: Callable[[], float], sleep: Callable[[float], None]) -> dict:
    while True:
        row = _checked_run(actions.run(repo, run_id), repo, title)
        if row["status"] == COMPLETED:
            return row
        if clock() >= deadline:
            raise BuildError(f"build run {run_id} did not finish within {timeout_s // 60} minutes")
        sleep(POLL_SECONDS)


def _artifact(rows: list[dict], name: str, limit: int, run_id: int) -> dict | None:
    found = [a for a in rows if a["name"] == name]
    if len(found) > 1:
        raise ContractError(f"run {run_id} has {len(found)} {name} artifacts")
    if not found:
        return None
    if found[0]["expired"]:
        raise ContractError(f"run {run_id}'s {name} artifact has expired")
    if found[0]["size_in_bytes"] > limit:
        raise ContractError(f"run {run_id}'s {name} artifact is over {limit} bytes")
    return found[0]


def _download(actions: Actions, repo: str, run_id: int, artifact: dict, dest: Path, limit: int) -> Path:
    actions.download(repo, artifact["id"], dest)
    if not dest.is_file() or dest.stat().st_size > limit:
        raise ContractError(f"run {run_id}'s {artifact['name']} artifact did not download within the size limit")
    return dest


def fetch_video(actions: Actions, channel: ChannelConfig, run_id: int, workdir: Path,
                text_check: TextCheck) -> Video | None:
    """The run's checked video with its evidence hash, or None when the run uploaded no `video` artifact (nothing
    new). The evidence must be there when the channel requires it, and is checked whenever it is there."""
    repo = channel.brand_repo
    rows = actions.artifacts(repo, run_id)
    artifact = _artifact(rows, ARTIFACT_NAME, MAX_ARTIFACT_BYTES, run_id)
    if artifact is None:
        return None
    zip_path = _download(actions, repo, run_id, artifact, workdir / ZIP_NAME, MAX_ARTIFACT_BYTES)
    video = read_artifact(zip_path, workdir / "video", synthetic=channel.synthetic_voice, text_check=text_check,
                          max_seconds=channel.max_seconds,
                          platform_max_seconds=reel_max_seconds(channel.platforms))
    evidence = _artifact(rows, EVIDENCE_ARTIFACT, MAX_EVIDENCE_ARTIFACT_BYTES, run_id)
    if evidence is None:
        if channel.evidence_required:
            raise ContractError(f"run {run_id} has no {EVIDENCE_ARTIFACT} artifact; channel {channel.id} requires one")
        return video
    evidence_zip = _download(actions, repo, run_id, evidence, workdir / EVIDENCE_ZIP_NAME, MAX_EVIDENCE_ARTIFACT_BYTES)
    return replace(video, evidence_sha256=read_evidence(evidence_zip, video.id))


def start_build(actions: Actions, channel: ChannelConfig, posted: list[str], request: str, workdir: Path,
                text_check: TextCheck, *, timeout_s: int = WAIT_SECONDS, clock: Callable[[], float] = time.time,
                sleep: Callable[[float], None] = time.sleep) -> tuple[int, Video | None]:
    """Dispatches the build, finds and waits for its run, and returns (run id, checked video or None). The desk
    decides beforehand whether a build may start (ledger.skip_reason) and reads its items again afterwards."""
    if not REQUEST.match(request):
        raise BuildError("the request id is not a slug")
    repo = channel.brand_repo
    title = run_name(channel.id, request)
    started = datetime.fromtimestamp(clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    deadline = clock() + timeout_s
    inputs = {"channel": channel.id, "posted": json.dumps(posted), "request": request}
    run_id = actions.dispatch(repo, WORKFLOW, actions.default_branch(repo), inputs)
    run_id = run_id or _find_run(actions, repo, title, started, deadline, clock, sleep)
    run = _wait(actions, repo, run_id, title, deadline, timeout_s, clock, sleep)
    if run["conclusion"] != SUCCESS:
        raise BuildError(f"build run {run_id} ended {run['conclusion']}; read its log in {repo}")
    video = fetch_video(actions, channel, run_id, workdir, text_check)
    if video is not None and video.id in posted:
        raise ContractError(f"run {run_id} returned video {video.id}, which was already posted or rejected")
    return run_id, video


def video_ref(channel: ChannelConfig, run_id: int, video: Video) -> VideoRef:
    """The record a desk keeps for a checked build: its ids, hashes and the channel's platforms."""
    return VideoRef(schema_version=1, channel=channel.id, video_id=video.id, run_id=run_id,
                    video_sha256=video.video_sha256, meta_sha256=video.meta_sha256,
                    platforms=[p for p in ALL_PLATFORMS if p in channel.platforms],
                    evidence_sha256=video.evidence_sha256)


def same_bytes(ref: VideoRef, video: Video) -> bool:
    """True when a rebuild returned exactly the bytes the record holds."""
    return ((ref.video_sha256, ref.meta_sha256, ref.evidence_sha256)
            == (video.video_sha256, video.meta_sha256, video.evidence_sha256))
