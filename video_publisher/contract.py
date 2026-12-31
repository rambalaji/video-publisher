"""The build contract, checked: what a brand's build-video.yml must hand back, and the record a desk keeps of it.

A build is untrusted input. Its `video` artifact must be a zip holding exactly `video.mp4` and `meta.json` at its
root. meta.json is {"id", "title", "description"} and nothing else. The MP4 must be 1080x1920 and within the
platform limits and its channel's max_seconds. The title and description are held to the platform limits here and to
the desk's own word rules through the `text_check` it passes in; the package holds no word list.

Title and description are brand words: they go to the approver and the platform APIs only. So no message raised here
quotes them (or any other file content), the dataclass holding them hides them from repr, and meta.json is not
validated with pydantic, whose errors echo the input. The record (`VideoRef`) holds ids and hashes only."""
import hashlib
import json
import re
import struct
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from video_publisher.channel import Platform, Strict
from video_publisher.errors import Refused
from video_publisher.platforms import REEL_MAX_SECONDS, REEL_MIN_SECONDS
from video_publisher.youtube import DESCRIPTION_MAX_BYTES, TITLE_MAX_CHARS

ARTIFACT_NAME = "video"
VIDEO_FILE = "video.mp4"
META_FILE = "meta.json"
META_KEYS = frozenset({"id", "title", "description"})
VIDEO_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
WIDTH, HEIGHT = 1080, 1920
# Platform limits, the tightest of Facebook Reels, Instagram Reels and YouTube.
MAX_VIDEO_BYTES = 100_000_000  # the size today's reels are held to (rendered.MAX_REEL_BYTES)
MIN_SECONDS, MAX_SECONDS = REEL_MIN_SECONDS, REEL_MAX_SECONDS  # Facebook Reels: 3 to 90 seconds
DESCRIPTION_MAX_CHARS = 2200  # Instagram caption limit; YouTube's DESCRIPTION_MAX_BYTES applies too
MAX_META_BYTES = 16_000
MAX_ARTIFACT_BYTES = MAX_VIDEO_BYTES + MAX_META_BYTES  # the zip as GitHub reports it (compressed)
NOT_ALLOWED_MARKS = "<>"  # YouTube refuses them in a title or description
SYMLINK_MODE = 0o120000
# Where width and height sit in a tkhd payload: after version and flags, the times, track id, duration, the
# reserved, layer, group and volume fields and the 36-byte matrix. Version 1 widens three fields to 64 bits.
TKHD_SIZE_OFFSET_V0, TKHD_SIZE_OFFSET_V1 = 76, 88
FILE_TYPE_MASK = 0o170000
# The brand's build writes it, so the approver reads it before deciding; a synthetic_voice channel's build is refused
# when its description does not end with it, exactly.
AI_VOICE_LINE = "Narrated by an AI-generated voice."
AI_VOICE_ENDING = f"\n\n{AI_VOICE_LINE}"
# What backs the video: its own artifact from the same run, holding only evidence.json. It holds the
# script, so it is untrusted brand text like meta.json: read for its id only, never quoted, and kept as a hash.
EVIDENCE_ARTIFACT = "evidence"
EVIDENCE_FILE = "evidence.json"
MAX_EVIDENCE_BYTES = 256_000  # a script, its claims and their sources; far under this
MAX_EVIDENCE_ARTIFACT_BYTES = MAX_EVIDENCE_BYTES  # compressed JSON is smaller than the file
HEX64 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
VideoId = Annotated[str, StringConstraints(pattern=VIDEO_ID.pattern)]
_FENCED_JSON = re.compile(r"```json\s*\n(?P<json>.*?)\n```", re.DOTALL)


class ContractError(Refused):
    """The build is outside the contract. The message names the file and the rule, never its content."""


# (title, description) -> None. The desk's word rules: raises ContractError with a reason that never quotes the text.
TextCheck = Callable[[str, str], None]


@dataclass(frozen=True)
class Video:
    id: str
    path: Path
    video_sha256: str
    meta_sha256: str
    title: str = field(repr=False)
    description: str = field(repr=False)
    evidence_sha256: str | None = None  # set by fetch_video once the evidence artifact is read


class VideoRef(Strict):
    """The record of one built video: the only thing a desk keeps. Ids and hashes, no words."""
    schema_version: Literal[1]
    channel: str
    video_id: VideoId
    run_id: Annotated[int, Field(gt=0)]
    video_sha256: HEX64
    meta_sha256: HEX64
    platforms: list[Platform] = Field(min_length=1)
    evidence_sha256: HEX64 | None = None  # None only where the channel does not require evidence

    def pin(self) -> str:
        """What Approve binds to: all of it. Changing any id, hash or platform voids an approval."""
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def ref_body(ref: VideoRef) -> str:
    return (f"```json\n{json.dumps(ref.model_dump(), indent=2)}\n```\n"
            "Ids and hashes only. The video, title and description are on the approval card.")


def parse_ref(body: str, channel_id: str) -> VideoRef:
    found = _FENCED_JSON.search(body or "")
    if found is None:
        raise ContractError("the video item body has no fenced json block")
    try:
        ref = VideoRef.model_validate(json.loads(found["json"]))
    except (json.JSONDecodeError, ValueError) as exc:  # the body holds ids and hashes only, so its errors may show
        raise ContractError(f"the video item body is not a valid video record: {exc}") from None
    if ref.channel != channel_id:
        raise ContractError(f"the video item belongs to channel {ref.channel}, not {channel_id}")
    return ref


# --- the artifact ------------------------------------------------------------------------------------------------

def _member_bytes(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.is_dir() or (info.external_attr >> 16) & FILE_TYPE_MASK == SYMLINK_MODE:
        raise ContractError(f"artifact entry {info.filename} is not a regular file")
    if info.file_size > limit:
        raise ContractError(f"{info.filename} is over {limit} bytes")
    with archive.open(info) as stream:
        data = stream.read(limit + 1)  # the header can lie; the stream cannot
    if len(data) > limit:
        raise ContractError(f"{info.filename} is over {limit} bytes")
    return data


def read_artifact(zip_path: Path, outdir: Path, *, synthetic: bool, text_check: TextCheck,
                  max_seconds: int | None, platform_max_seconds: int = MAX_SECONDS) -> Video:
    """The checked video from a downloaded `video` artifact zip; `video.mp4` is written to `outdir`. `synthetic`:
    the description must end with the AI-voice line. `max_seconds` is the channel's; `platform_max_seconds` is the
    tightest limit of the channel's platforms (platforms.reel_max_seconds); `text_check` is the desk's."""
    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise ContractError("the artifact is not a readable zip") from None
    with archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        if sorted(names) != sorted({VIDEO_FILE, META_FILE}):
            missing = sorted({VIDEO_FILE, META_FILE} - set(names))
            raise ContractError(f"the artifact must hold exactly {VIDEO_FILE} and {META_FILE} at its root "
                                f"({len(names)} entries, missing: {', '.join(missing) or 'none'})")
        try:
            by_name = {info.filename: info for info in infos}
            meta_bytes = _member_bytes(archive, by_name[META_FILE], MAX_META_BYTES)
            video_bytes = _member_bytes(archive, by_name[VIDEO_FILE], MAX_VIDEO_BYTES)
        except (zipfile.BadZipFile, OSError, RuntimeError, EOFError):  # a corrupt or encrypted member
            raise ContractError("an artifact entry could not be read") from None
    video_id, title, description = parse_meta(meta_bytes)
    seconds = check_mp4(video_bytes, platform_max_seconds)
    if max_seconds is not None and seconds > max_seconds:
        raise ContractError(f"{VIDEO_FILE} is {seconds:.1f} s long; this channel allows at most {max_seconds} s")
    check_text(title, description)
    if synthetic and not description.endswith(AI_VOICE_ENDING):
        raise ContractError("the description does not end with the AI-voice line after a blank line; "
                            "a synthetic_voice channel requires it")
    text_check(title, description)
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / VIDEO_FILE
    path.write_bytes(video_bytes)
    return Video(video_id, path, hashlib.sha256(video_bytes).hexdigest(), hashlib.sha256(meta_bytes).hexdigest(),
                 title, description)


def read_evidence(zip_path: Path, video_id: str) -> str:
    """The sha256 of a downloaded `evidence` artifact's evidence.json, once it is the only entry, within the size limit,
    a JSON object and about this video. Messages name the file and the rule, never its content."""
    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise ContractError(f"the {EVIDENCE_ARTIFACT} artifact is not a readable zip") from None
    with archive:
        infos = archive.infolist()
        if [info.filename for info in infos] != [EVIDENCE_FILE]:
            raise ContractError(f"the {EVIDENCE_ARTIFACT} artifact must hold exactly {EVIDENCE_FILE} at its root "
                                f"({len(infos)} entries)")
        try:
            data = _member_bytes(archive, infos[0], MAX_EVIDENCE_BYTES)
        except (zipfile.BadZipFile, OSError, RuntimeError, EOFError):
            raise ContractError(f"{EVIDENCE_FILE} could not be read") from None
    try:
        evidence = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ContractError(f"{EVIDENCE_FILE} is not UTF-8 JSON") from None
    if not isinstance(evidence, dict):
        raise ContractError(f"{EVIDENCE_FILE} is not a JSON object")
    if evidence.get("id") != video_id:
        raise ContractError(f"{EVIDENCE_FILE} is not about video {video_id}")
    return hashlib.sha256(data).hexdigest()


def parse_meta(data: bytes) -> tuple[str, str, str]:
    """(id, title, description). Messages name keys and rules only."""
    try:
        meta = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ContractError(f"{META_FILE} is not UTF-8 JSON") from None
    if not isinstance(meta, dict):
        raise ContractError(f"{META_FILE} is not a JSON object")
    if set(meta) != META_KEYS:
        raise ContractError(f"{META_FILE} must have exactly the keys {', '.join(sorted(META_KEYS))} "
                            f"({len(set(meta) - META_KEYS)} extra, {len(META_KEYS - set(meta))} missing)")
    wrong = sorted(key for key in META_KEYS if not isinstance(meta[key], str))
    if wrong:
        raise ContractError(f"{META_FILE} keys must be strings: {', '.join(wrong)}")
    if not VIDEO_ID.match(meta["id"]):
        raise ContractError(f"{META_FILE} id is not a slug matching {VIDEO_ID.pattern}")
    return meta["id"], meta["title"], meta["description"]


def check_text(title: str, description: str) -> None:
    """Refused, never shortened: what goes up is what the approver saw."""
    if not title.strip() or len(title) > TITLE_MAX_CHARS:
        raise ContractError(f"the title must be 1 to {TITLE_MAX_CHARS} characters")
    if len(description) > DESCRIPTION_MAX_CHARS:
        raise ContractError(f"the description is over {DESCRIPTION_MAX_CHARS} characters")
    if len(description.encode()) > DESCRIPTION_MAX_BYTES:
        raise ContractError(f"the description is over {DESCRIPTION_MAX_BYTES} bytes")
    for name, text in (("title", title), ("description", description)):
        if any(mark in text for mark in NOT_ALLOWED_MARKS):
            raise ContractError(f"the {name} contains < or >, which YouTube does not accept")
        if any(ord(char) < ord(" ") and char not in "\n\t" for char in text):
            raise ContractError(f"the {name} contains a control character")


# --- the MP4 -----------------------------------------------------------------------------------------------------

def _boxes(data: bytes, start: int, end: int):
    """(type, payload start, payload end) of each box in data[start:end]. A malformed box is refused."""
    position = start
    while position < end:
        if end - position < 8:
            raise ContractError(f"{VIDEO_FILE} is not a valid MP4 (truncated box)")
        size, kind = struct.unpack(">I4s", data[position:position + 8])
        header = 8
        if size == 1:
            if end - position < 16:
                raise ContractError(f"{VIDEO_FILE} is not a valid MP4 (truncated box)")
            size = struct.unpack(">Q", data[position + 8:position + 16])[0]
            header = 16
        elif size == 0:
            size = end - position
        if size < header or position + size > end:
            raise ContractError(f"{VIDEO_FILE} is not a valid MP4 (bad box size)")
        yield kind, position + header, position + size
        position += size


def _child(data: bytes, start: int, end: int, kind: bytes) -> tuple[int, int] | None:
    for found, payload, stop in _boxes(data, start, end):
        if found == kind:
            return payload, stop
    return None


def _track_size(data: bytes, payload: int, stop: int) -> tuple[int, int]:
    tkhd = _child(data, payload, stop, b"tkhd")
    if tkhd is None:
        raise ContractError(f"{VIDEO_FILE} has a track with no header")
    start, end = tkhd
    offset = start + (TKHD_SIZE_OFFSET_V1 if data[start] == 1 else TKHD_SIZE_OFFSET_V0)
    if offset + 8 > end:
        raise ContractError(f"{VIDEO_FILE} has a truncated track header")
    width, height = struct.unpack(">II", data[offset:offset + 8])
    return width >> 16, height >> 16  # 16.16 fixed point


def _is_video_track(data: bytes, payload: int, stop: int) -> bool:
    mdia = _child(data, payload, stop, b"mdia")
    hdlr = mdia and _child(data, *mdia, b"hdlr")
    return bool(hdlr) and data[hdlr[0] + 8:hdlr[0] + 12] == b"vide"


def _duration_seconds(data: bytes, start: int, end: int) -> float:
    if data[start] == 1:
        timescale, duration = struct.unpack(">IQ", data[start + 20:start + 32])
    else:
        timescale, duration = struct.unpack(">II", data[start + 12:start + 20])
    if timescale == 0:
        raise ContractError(f"{VIDEO_FILE} has no timescale")
    return duration / timescale


def check_mp4(data: bytes, max_seconds: int = MAX_SECONDS) -> float:
    """An MP4 with one video track at 1080x1920, of a length every platform takes; its length in seconds. Parsed
    here, without ffprobe."""
    boxes = list(_boxes(data, 0, len(data)))
    if not boxes or boxes[0][0] != b"ftyp":
        raise ContractError(f"{VIDEO_FILE} is not an MP4")
    moov = next(((payload, stop) for kind, payload, stop in boxes if kind == b"moov"), None)
    if moov is None:
        raise ContractError(f"{VIDEO_FILE} has no movie header (moov)")
    mvhd = _child(data, *moov, b"mvhd")
    if mvhd is None or mvhd[1] - mvhd[0] < 32:
        raise ContractError(f"{VIDEO_FILE} has no readable movie header (mvhd)")
    tracks = [(payload, stop) for kind, payload, stop in _boxes(data, *moov) if kind == b"trak"]
    video = [track for track in tracks if _is_video_track(data, *track)]
    if len(video) != 1:
        raise ContractError(f"{VIDEO_FILE} must have exactly one video track, it has {len(video)}")
    width, height = _track_size(data, *video[0])
    if (width, height) != (WIDTH, HEIGHT):
        raise ContractError(f"{VIDEO_FILE} is {width}x{height}, not {WIDTH}x{HEIGHT}")
    seconds = _duration_seconds(data, *mvhd)
    if not MIN_SECONDS <= seconds <= max_seconds:
        raise ContractError(f"{VIDEO_FILE} is {seconds:.1f} s long; it must be {MIN_SECONDS} to {max_seconds} s")
    return seconds
