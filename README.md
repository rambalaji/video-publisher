# video-publisher

A small Python package that checks a short video built by a brand repo's `build-video.yml` and publishes it
(unlisted unless the channel asks for public) once a person has approved it. Each "desk" (the repo that holds a
channel's files, approvals and posting secrets) installs it and adds what is its own: how the approval card is shown,
how the decision is read, its word rules, and its workflows.

The package holds code only: no brand words, no word lists, no ids and no secrets. Python 3.12+, depends on
`pydantic` and `pyyaml` only. Platform calls use the standard library.

## Modules

| Module | What it does |
|---|---|
| `channel` | The channel file model (`kind: video-channel`) with a typed `approval:` block: `{kind: slack, channel_id, approvers}` or `{kind: issue, approver}`. `load_channel(id, directory)`, `channel_ids(directory)`. |
| `contract` | The artifact checks: zip root, `meta.json` keys, MP4 size, dimensions and length, the AI-voice line, the evidence artifact, the hashes. `VideoRef` (ids and hashes only) and its `pin()`. The desk passes its word rules in as `text_check(title, description)`. |
| `actions` | The `Actions` protocol over a brand repo's GitHub Actions, and `GhActions` (the `gh` CLI with `BRAND_GH_TOKEN`). |
| `build` | `start_build`: dispatch `build-video.yml`, find the run by its run name, wait, download from that run only, check. Also `fetch_video`, `video_ref`, `same_bytes`. Opens no card. |
| `ledger` | Posted ids, pending items and the NZ weekly count, from issue dicts the desk supplies. The publish marker format (`published_marker`, `published`) and `skip_reason`. |
| `publish` | `publish_approved`: checks the `Approval(pin, approver, listened)`, downloads the artifact again and compares every hash, then posts. It is a dry run unless the channel and `PUBLISH_LIVE` both say live. One marker per platform goes through the desk's `mark`; an unknown result is never retried. Also `marker_comment`. |
| `youtube`, `meta` | The upload adapters. A YouTube upload is unlisted unless the channel sets `youtube_privacy: public`. |
| `youtube_login` | `python -m video_publisher.youtube_login --project <id> --repo <owner/name>`: a one-time login on the owner's own computer. It stores `<ID>_YOUTUBE_*` on that repo through `gh secret set` on stdin. |

Every refusal subclasses `video_publisher.errors.Refused`. No message quotes a title, description, script or
credential.

## Installing it in a desk

Pin it by commit SHA, never by branch:

```
pip install "video-publisher @ git+https://github.com/rambalaji/video-publisher@<sha>"
```

or in `pyproject.toml`:

```
dependencies = ["video-publisher @ git+https://github.com/rambalaji/video-publisher@<sha>"]
```

Move the pin in its own pull request, after this repo's CI is green on that SHA.

## Developing

```
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check . && .venv/bin/pytest -q
```

The tests are deterministic and make no network calls.
