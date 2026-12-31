"""The build contract: what a brand's build-video artifact must be (design: "Build contract", "Testing")."""
import hashlib
import io
import stat
import zipfile
from pathlib import Path

import pytest

from tests.video_support import (
    DESCRIPTION,
    SCRIPT,
    TITLE,
    Words,
    artifact_zip,
    evidence,
    evidence_zip,
    meta,
    mp4,
    no_text_check,
)
from video_publisher.contract import (
    AI_VOICE_LINE,
    DESCRIPTION_MAX_CHARS,
    MAX_EVIDENCE_BYTES,
    ContractError,
    VideoRef,
    check_mp4,
    parse_ref,
    read_artifact,
    read_evidence,
    ref_body,
)


def _read(tmp_path, data: bytes, text_check=no_text_check):
    path = tmp_path / "video.zip"
    path.write_bytes(data)
    return read_artifact(path, tmp_path / "out", synthetic=False, text_check=text_check, max_seconds=None)


def _refused(tmp_path, data: bytes, match: str):
    with pytest.raises(ContractError, match=match) as caught:
        _read(tmp_path, data)
    assert TITLE not in str(caught.value) and DESCRIPTION not in str(caught.value)


def test_a_good_artifact_is_read_with_both_hashes(tmp_path):
    video = _read(tmp_path, artifact_zip())
    assert video.id == "first-video" and video.title == TITLE and video.description == DESCRIPTION
    assert video.path.read_bytes() == mp4()
    assert len(video.video_sha256) == len(video.meta_sha256) == 64
    assert TITLE not in repr(video) and DESCRIPTION not in repr(video)


@pytest.mark.parametrize("version", [0, 1])
def test_both_mp4_header_versions_are_read(version):
    check_mp4(mp4(version=version))


@pytest.mark.parametrize("bad_id", ["", "Upper", "-leading", "has space", "a" * 65, "dots.no", "slash/no"])
def test_a_bad_id_is_refused(tmp_path, bad_id):
    _refused(tmp_path, artifact_zip({"video.mp4": mp4(), "meta.json": meta(id=bad_id)}), "slug")


def test_an_extra_file_is_refused(tmp_path):
    _refused(tmp_path, artifact_zip({"video.mp4": mp4(), "meta.json": meta(), "notes.txt": b"x"}), "exactly")


@pytest.mark.parametrize("missing", ["video.mp4", "meta.json"])
def test_a_missing_file_is_refused(tmp_path, missing):
    entries = {"video.mp4": mp4(), "meta.json": meta()}
    del entries[missing]
    _refused(tmp_path, artifact_zip(entries), f"missing: {missing}")


def test_a_file_in_a_folder_is_refused(tmp_path):
    _refused(tmp_path, artifact_zip({"out/video.mp4": mp4(), "meta.json": meta()}), "exactly")


def test_a_symlink_entry_is_refused(tmp_path):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        link = zipfile.ZipInfo("video.mp4")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "/etc/passwd")
        archive.writestr("meta.json", meta())
    _refused(tmp_path, out.getvalue(), "not a regular file")


def test_not_a_zip_is_refused(tmp_path):
    _refused(tmp_path, b"not a zip", "readable zip")


def test_an_oversize_video_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("video_publisher.contract.MAX_VIDEO_BYTES", 2000)
    _refused(tmp_path, artifact_zip({"video.mp4": mp4(padding=4000), "meta.json": meta()}), "over 2000 bytes")


def test_a_lying_zip_header_is_caught_while_reading(tmp_path, monkeypatch):
    """A member whose header claims a small size is still cut off at the limit once read."""
    monkeypatch.setattr("video_publisher.contract.MAX_VIDEO_BYTES", 2000)
    data = artifact_zip({"video.mp4": mp4(padding=4000), "meta.json": meta()})
    original = zipfile.ZipFile.infolist

    def lying(self):
        infos = original(self)
        for info in infos:
            info.file_size = 10
        return infos
    monkeypatch.setattr(zipfile.ZipFile, "infolist", lying)
    with pytest.raises(ContractError):  # zipfile itself may also notice the lie; either way nothing is read past it
        _read(tmp_path, data)


@pytest.mark.parametrize("width,height", [(1920, 1080), (720, 1280), (1080, 1080)])
def test_wrong_dimensions_are_refused(tmp_path, width, height):
    _refused(tmp_path, artifact_zip({"video.mp4": mp4(width, height), "meta.json": meta()}), f"{width}x{height}")


@pytest.mark.parametrize("data", [b"\0" * 64, b"RIFF0000WAVEfmt ", mp4()[:40]])
def test_not_an_mp4_is_refused(tmp_path, data):
    _refused(tmp_path, artifact_zip({"video.mp4": data, "meta.json": meta()}), "MP4|moov|box")


def test_two_video_tracks_are_refused(tmp_path):
    _refused(tmp_path, artifact_zip({"video.mp4": mp4(video_tracks=2), "meta.json": meta()}), "exactly one video track")


@pytest.mark.parametrize("seconds", [2.9, 90.1])
def test_a_length_no_platform_takes_is_refused(tmp_path, seconds):
    _refused(tmp_path, artifact_zip({"video.mp4": mp4(seconds=seconds), "meta.json": meta()}), "3 to 90 s")


@pytest.mark.parametrize("data,match", [
    (b"\xff\xfe", "UTF-8 JSON"),
    (b"[1]", "object"),
    (b'{"id": "a", "title": "t", "description": "d", "extra": "x"}', "exactly the keys"),
    (b'{"id": "a", "title": "t"}', "exactly the keys"),
    (b'{"id": "a", "title": 5, "description": "d"}', "strings: title"),
])
def test_bad_meta_is_refused(tmp_path, data, match):
    _refused(tmp_path, artifact_zip({"video.mp4": mp4(), "meta.json": data}), match)


@pytest.mark.parametrize("fields,match", [
    ({"title": ""}, "title must be 1 to 100"),
    ({"title": "t" * 101}, "title must be 1 to 100"),
    ({"description": "d" * (DESCRIPTION_MAX_CHARS + 1)}, f"over {DESCRIPTION_MAX_CHARS} characters"),
    ({"description": "€" * 1700}, "over 5000 bytes"),  # 1,700 characters, 5,100 bytes
    ({"title": "a <b> title"}, "title contains < or >"),
    ({"description": "x > y"}, "description contains < or >"),
    ({"title": "bell\x07"}, "control character"),
])
def test_title_or_description_over_the_platform_limits_is_refused(tmp_path, fields, match):
    _refused(tmp_path, artifact_zip({"video.mp4": mp4(), "meta.json": meta(**fields)}), match)


@pytest.mark.parametrize("fields,surface", [
    ({"title": "A forbidden result"}, "title"),
    ({"description": "Ask about our forbidden rates"}, "description"),
])
def test_title_and_description_are_held_to_the_desks_text_check(tmp_path, fields, surface):
    with pytest.raises(ContractError, match=f"the {surface} fails the test word rules") as caught:
        _read(tmp_path, artifact_zip({"video.mp4": mp4(), "meta.json": meta(**fields)}), Words("forbidden"))
    assert "forbidden result" not in str(caught.value) and "forbidden rates" not in str(caught.value)


def test_the_text_check_gets_the_exact_words_once_the_platform_limits_pass(tmp_path):
    words = Words()
    _read(tmp_path, artifact_zip(), words)
    assert words.calls == [(TITLE, DESCRIPTION)]
    with pytest.raises(ContractError, match="title must be 1 to 100"):
        _read(tmp_path, artifact_zip({"video.mp4": mp4(), "meta.json": meta(title="t" * 101)}), words)
    assert len(words.calls) == 1  # the package's own limits come first


def test_a_failing_text_check_writes_no_video(tmp_path):
    with pytest.raises(ContractError):
        _read(tmp_path, artifact_zip(), Words(TITLE))
    assert not (tmp_path / "out" / "video.mp4").exists()


def test_the_record_round_trips_and_its_pin_covers_every_field():
    ref = VideoRef(schema_version=1, channel="ch-test", video_id="v1", run_id=9, video_sha256="a" * 64,
                   meta_sha256="b" * 64, platforms=["youtube"])
    assert parse_ref(ref_body(ref), "ch-test") == ref
    for change in ({"video_id": "v2"}, {"run_id": 10}, {"video_sha256": "c" * 64}, {"meta_sha256": "c" * 64},
                   {"platforms": ["facebook"]}):
        assert ref.model_copy(update=change).pin() != ref.pin()


def test_a_record_for_another_channel_is_refused():
    ref = VideoRef(schema_version=1, channel="ch-other", video_id="v1", run_id=9, video_sha256="a" * 64,
                   meta_sha256="b" * 64, platforms=["youtube"])
    with pytest.raises(ContractError, match="belongs to channel ch-other"):
        parse_ref(ref_body(ref), "ch-test")


# --- the AI-voice line, written by the build ----------------------------------------------------------------------

def _described(tmp_path, description, synthetic, name="v"):
    path = tmp_path / f"{name}.zip"
    path.write_bytes(artifact_zip({"video.mp4": mp4(), "meta.json": meta(description=description)}))
    return read_artifact(path, tmp_path / name, synthetic=synthetic, text_check=no_text_check, max_seconds=None)


def test_a_synthetic_voice_build_must_end_with_the_ai_voice_line(tmp_path):
    assert AI_VOICE_LINE == "Narrated by an AI-generated voice."
    assert _described(tmp_path, f"Words.\n\n{AI_VOICE_LINE}", True).description == f"Words.\n\n{AI_VOICE_LINE}"  # not doubled


@pytest.mark.parametrize("description", [
    "Words.",  # missing
    f"Words. {AI_VOICE_LINE}",  # no blank line before it
    f"Words.\n\n{AI_VOICE_LINE.lower()}",  # reworded
    f"Words.\n\n{AI_VOICE_LINE}\nMore words.",  # not the last line
    f"{AI_VOICE_LINE}",  # no description before it
])
def test_a_synthetic_voice_build_without_the_exact_line_is_refused(tmp_path, description):
    with pytest.raises(ContractError, match="AI-voice line") as raised:
        _described(tmp_path, description, True)
    assert "Words" not in str(raised.value)


def test_a_channel_without_a_synthetic_voice_does_not_need_the_line(tmp_path):
    assert _described(tmp_path, "Words.", False).description == "Words."


def test_the_description_limit_counts_the_line_the_build_wrote(tmp_path):
    over = "d" * (DESCRIPTION_MAX_CHARS - len(AI_VOICE_LINE)) + f"\n\n{AI_VOICE_LINE}"
    with pytest.raises(ContractError, match=f"over {DESCRIPTION_MAX_CHARS} characters"):
        _described(tmp_path, over, True)


# --- evidence.json ---------------------------------------------------------------------------------------------------

def _evidence(tmp_path, data: bytes) -> Path:
    path = tmp_path / "evidence.zip"
    path.write_bytes(data)
    return path


def test_evidence_is_hashed_byte_for_byte(tmp_path):
    raw = evidence()
    assert read_evidence(_evidence(tmp_path, evidence_zip()), "first-video") == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize(("data", "rule"), [
    (b"not a zip", "not a readable zip"),
    (lambda: evidence_zip({"evidence.json": evidence(), "extra.txt": b"x"}), "exactly evidence.json"),
    (lambda: evidence_zip({"dir/evidence.json": evidence()}), "exactly evidence.json"),
    (lambda: evidence_zip({"evidence.json": b"\xff"}), "not UTF-8 JSON"),
    (lambda: evidence_zip({"evidence.json": b"[1]"}), "not a JSON object"),
    (lambda: evidence_zip({"evidence.json": evidence(id="another-video")}), "not about video first-video"),
    (lambda: evidence_zip({"evidence.json": b" " * (MAX_EVIDENCE_BYTES + 1)}), f"over {MAX_EVIDENCE_BYTES} bytes"),
])
def test_evidence_outside_the_contract_is_refused_without_quoting_it(tmp_path, data, rule):
    data = data() if callable(data) else data
    with pytest.raises(ContractError, match=rule) as raised:
        read_evidence(_evidence(tmp_path, data), "first-video")
    assert SCRIPT not in str(raised.value) and TITLE not in str(raised.value)


# --- the channel's max_seconds ---------------------------------------------------------------------------------------

def _built(tmp_path, *, seconds=20.0, title=TITLE, description=DESCRIPTION, max_seconds=None):
    path = tmp_path / "c.zip"
    path.write_bytes(artifact_zip({"video.mp4": mp4(seconds=seconds),
                                   "meta.json": meta(title=title, description=description)}))
    return read_artifact(path, tmp_path / "c", synthetic=False, text_check=no_text_check, max_seconds=max_seconds)


def test_check_mp4_returns_the_length():
    assert check_mp4(mp4(seconds=42.5)) == 42.5


def test_check_mp4_takes_the_platforms_limit():
    assert check_mp4(mp4(seconds=180.0), 180) == 180.0
    with pytest.raises(ContractError, match="it must be 3 to 180 s"):
        check_mp4(mp4(seconds=181.0), 180)
    with pytest.raises(ContractError, match="it must be 3 to 90 s"):
        check_mp4(mp4(seconds=91.0))  # the default is still the tightest platform's


def test_a_video_over_max_seconds_is_refused_and_one_at_it_passes(tmp_path):
    with pytest.raises(ContractError, match="20.5 s long; this channel allows at most 20 s"):
        _built(tmp_path, seconds=20.5, max_seconds=20)
    assert _built(tmp_path, seconds=20.0, max_seconds=20).id == "first-video"


def test_without_max_seconds_only_the_platform_limit_applies(tmp_path):
    assert _built(tmp_path, seconds=90.0).id == "first-video"
    with pytest.raises(ContractError, match="it must be 3 to 90 s"):
        _built(tmp_path, seconds=90.5, max_seconds=None)
