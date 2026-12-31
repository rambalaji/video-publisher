"""Shared pieces for the tests: a stub build in the test channel. Nothing here reaches the network. Every id here is
a made-up placeholder shape, never a real channel, user or repo."""
import io
import json
import struct
import zipfile
from pathlib import Path

from video_publisher.contract import ContractError, ref_body
from video_publisher.ledger import published_marker

BRAND_REPO = "example/video-stub"
OPS_REPO = "example/ops-desk"
CHANNEL = "CTESTCHAN01"  # a Slack channel id shape, made up
APPROVER = "UTESTUSER01"  # a Slack user id shape, made up
BOT = "desk-bot[bot]"
CHANNEL_ID = "ch-test"
TITLE = "SENTINEL-TITLE-q7x"  # brand words: must never reach GitHub or a log
DESCRIPTION_WORDS = "SENTINEL-DESCRIPTION-k2v"  # the brand's own words; JSON escapes the line breaks around them
DESCRIPTION = f"{DESCRIPTION_WORDS}, plain words only.\n\nNarrated by an AI-generated voice."  # as the build writes it
AI_ENDING = "\n\nNarrated by an AI-generated voice."
SCRIPT = "SENTINEL-SCRIPT-w8p"  # evidence.json's script: brand words, must never reach GitHub or a log
REQUEST = "vb-1-1"
RUN_ID = 4242


def channel_yaml(**overrides) -> str:
    values = {
        "kind": "video-channel", "schema_version": 1, "id": CHANNEL_ID, "ops_repo": OPS_REPO, "enabled": True,
        "brand_repo": BRAND_REPO, "platforms": ["facebook", "instagram", "youtube"],
        "approval": {"kind": "slack", "channel_id": CHANNEL, "approvers": [APPROVER]}, "pipeline": "marketing",
        "claims_pack": "generic",
        "videos_per_week": 2, "synthetic_voice": True, "evidence_required": True, "publish_live": True,
        "meta_secrets": {"page_id": "CH_TEST_META_PAGE_ID", "page_access_token": "CH_TEST_META_PAGE_ACCESS_TOKEN",
                         "ig_business_id": "CH_TEST_META_IG_BUSINESS_ID"},
        "youtube_secrets": {"client_id": "CH_TEST_YOUTUBE_CLIENT_ID", "client_secret": "CH_TEST_YOUTUBE_CLIENT_SECRET",
                            "refresh_token": "CH_TEST_YOUTUBE_REFRESH_TOKEN"},
    }
    values.update(overrides)
    return json.dumps(values)  # JSON is YAML


def channel_dir(tmp_path: Path, **overrides) -> Path:
    directory = tmp_path / "projects"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{CHANNEL_ID}.yaml").write_text(channel_yaml(**overrides))
    return directory


# --- MP4 and artifact builders ------------------------------------------------------------------------------------

def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def _tkhd(width: int, height: int, version: int = 0) -> bytes:
    times = b"\0" * (8 + 8 + 4 + 4 + 8) if version == 1 else b"\0" * (4 + 4 + 4 + 4 + 4)
    body = bytes([version, 0, 0, 7]) + times + b"\0" * 8 + b"\0" * 8 + b"\0" * 36
    return _box(b"tkhd", body + struct.pack(">II", width << 16, height << 16))


def _mvhd(seconds: float, version: int = 0, timescale: int = 1000) -> bytes:
    duration = int(seconds * timescale)
    if version == 1:
        body = bytes([1, 0, 0, 0]) + b"\0" * 16 + struct.pack(">IQ", timescale, duration)
    else:
        body = bytes(4) + b"\0" * 8 + struct.pack(">II", timescale, duration)
    return _box(b"mvhd", body + b"\0" * 80)


def _trak(handler: bytes, width: int, height: int, version: int) -> bytes:
    hdlr = _box(b"hdlr", bytes(4) + bytes(4) + handler + bytes(12) + b"\0")
    return _box(b"trak", _tkhd(width, height, version) + _box(b"mdia", hdlr))


def mp4(width: int = 1080, height: int = 1920, seconds: float = 20.0, version: int = 0, video_tracks: int = 1,
        padding: int = 0) -> bytes:
    tracks = b"".join(_trak(b"vide", width, height, version) for _ in range(video_tracks))
    tracks += _trak(b"soun", 0, 0, version)
    return (_box(b"ftyp", b"isom" + bytes(4) + b"isomiso2") + _box(b"moov", _mvhd(seconds, version) + tracks)
            + _box(b"mdat", b"\0" * (16 + padding)))


def meta(**overrides) -> bytes:
    values = {"id": "first-video", "title": TITLE, "description": DESCRIPTION}
    values.update(overrides)
    return json.dumps({k: v for k, v in values.items() if v is not None}).encode()


def artifact_zip(entries: dict[str, bytes] | None = None) -> bytes:
    entries = {"video.mp4": mp4(), "meta.json": meta()} if entries is None else entries
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return out.getvalue()


def evidence(**overrides) -> bytes:
    values = {"version": 1, "id": "first-video", "script": {"title": TITLE, "scenes": [{"narration": SCRIPT}]}}
    values.update(overrides)
    return json.dumps(values).encode()


def evidence_zip(entries: dict[str, bytes] | None = None) -> bytes:
    return artifact_zip({"evidence.json": evidence()} if entries is None else entries)


# --- fakes ------------------------------------------------------------------------------------------------------

class FakeActions:
    """A stub build-video in the brand repo. `result` is a zip's bytes, None (nothing new) or "failure"."""

    def __init__(self, result=b"", *, return_id=True, title=None, path=".github/workflows/build-video.yml",
                 expired=False, status_polls=0, artifact_size=None, artifacts=None, evidence=b"", early_title=None):
        self.result = artifact_zip() if result == b"" else result
        self.evidence = evidence_zip() if evidence == b"" else evidence  # None: the run uploaded no evidence
        self.return_id, self.title, self.path, self.expired = return_id, title, path, expired
        self.status_polls, self.artifact_size, self._artifacts = status_polls, artifact_size, artifacts
        self.dispatched, self.downloads = [], 0
        self.run_title = ""
        self.early_title = early_title  # what GitHub shows while the run is unfinished, before its run-name is set

    def default_branch(self, repo):
        return "main"

    def dispatch(self, repo, workflow, ref, inputs):
        self.dispatched.append((repo, workflow, ref, dict(inputs)))
        self.run_title = self.title or f"build-video {inputs['channel']} {inputs['request']}"
        return RUN_ID if self.return_id else None

    def runs(self, repo, workflow, created_after):
        return [self._row()] if self.run_title else []

    def _row(self):
        done = self.status_polls <= 0
        self.status_polls -= 1
        conclusion = "failure" if self.result == "failure" else "success"
        title = self.early_title if self.early_title is not None and not done else self.run_title
        return {"id": RUN_ID, "display_title": title, "path": self.path, "event": "workflow_dispatch",
                "status": "completed" if done else "in_progress", "conclusion": conclusion if done else None,
                "repository": BRAND_REPO}

    def run(self, repo, run_id):
        assert run_id == RUN_ID
        return self._row()

    def artifacts(self, repo, run_id):
        if self._artifacts is not None:
            return self._artifacts
        if self.result in (None, "failure"):
            return []
        size = self.artifact_size if self.artifact_size is not None else len(self.result)
        rows = [{"id": 7, "name": "video", "expired": self.expired, "size_in_bytes": size}]
        if self.evidence is not None:
            rows.append({"id": 8, "name": "evidence", "expired": False, "size_in_bytes": len(self.evidence)})
        return rows

    def download(self, repo, artifact_id, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if artifact_id == 8:
            dest.write_bytes(self.evidence)
            return
        self.downloads += 1
        dest.write_bytes(self.result)


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def no_text_check(title: str, description: str) -> None:
    """A desk's word rules that allow everything."""


class Words:
    """A desk's word rules: refuses any title or description holding one of `banned`, by rule only; records calls."""

    def __init__(self, *banned: str):
        self.banned, self.calls = banned, []

    def __call__(self, title: str, description: str) -> None:
        self.calls.append((title, description))
        for surface, text in (("title", title), ("description", description)):
            if any(word in text for word in self.banned):
                raise ContractError(f"the {surface} fails the test word rules")


def issue(number: int, ref, *, labels=("source:video", "project:ch-test", "state:proposed"), state="open",
          comments=()) -> dict:
    """A desk issue as the ledger reads it."""
    return {"number": number, "labels": list(labels), "state": state, "body": ref_body(ref), "comments": list(comments)}


def marker_comment(platform: str, post: str = "1", when: str = "2026-12-28T00:00:00+00:00", author: str = BOT) -> dict:
    return {"author": author, "created_at": when,
            "body": f"{published_marker('test-desk', platform, 'x', post)}\nPublished."}
