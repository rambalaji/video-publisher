"""One video channel per brand: `<directory>/<channel-id>.yaml` with `kind: video-channel`.

A channel names no brand: its id is neutral, and the file holds only the brand's repo, who may approve and where, and
the NAMES of the posting secrets. The owner creates and enters the secret values; no agent handles them. Invalid config
fails loudly at load.

Who approves is a typed `approval:` block, one kind per desk: `slack` (a channel and its approvers) or `issue` (one
GitHub login, deciding by comment on an issue in `ops_repo`). How a decision is read is the desk's business."""
import re
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from video_publisher.platforms import FACEBOOK, INSTAGRAM, YOUTUBE, YOUTUBE_UNLISTED, reel_max_seconds

CHANNEL_KIND = "video-channel"
SCHEMA_VERSION = 1
SLACK_ID_PLACEHOLDERS = frozenset({"CREPLACEME", "UREPLACEME"})  # allowed only while disabled
LOGIN_PLACEHOLDER = "REPLACEME"  # an approver login not yet filled in; allowed only while disabled
REPO_PLACEHOLDER_OWNER = "REPLACEME"  # a repo not yet created; allowed only while disabled
SECRET_SHAPES = re.compile(r"xox[abpr]-|xapp-|sk-ant-|-----BEGIN|ghp_|github_pat_")

RepoName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")]
EnvVarName = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]+$")]
PositiveInt = Annotated[int, Field(gt=0)]
Platform = Literal["facebook", "instagram", "youtube"]
ChannelId = Annotated[str, StringConstraints(pattern=r"^ch-[a-z0-9]{2,28}$")]
SlackChannel = Annotated[str, StringConstraints(pattern=r"^C[A-Z0-9]{8,}$")]
SlackUser = Annotated[str, StringConstraints(pattern=r"^U[A-Z0-9]{8,}$")]
GitHubLogin = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")]
PackName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{1,40}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SlackApproval(Strict):
    """Decided in one Slack channel by one of its approvers (the desk checks the channel the decision came from)."""
    kind: Literal["slack"]
    channel_id: SlackChannel
    approvers: list[SlackUser] = Field(min_length=1)

    def allows(self, approver: str) -> bool:
        return approver in self.approvers


class IssueApproval(Strict):
    """Decided by one GitHub login, commenting on the video's issue in the channel's ops_repo."""
    kind: Literal["issue"]
    approver: GitHubLogin

    def allows(self, approver: str) -> bool:
        return approver == self.approver


ApprovalTarget = Annotated[SlackApproval | IssueApproval, Field(discriminator="kind")]


class MetaSecretNames(Strict):
    """Names of the env vars holding this channel's Meta credentials. Never the values."""
    page_id: EnvVarName
    page_access_token: EnvVarName
    ig_business_id: EnvVarName


class YouTubeSecretNames(Strict):
    """Names of the env vars holding this channel's YouTube upload login. Never the values."""
    client_id: EnvVarName
    client_secret: EnvVarName
    refresh_token: EnvVarName


class AppSecretNames(Strict):
    """Names of the repo secrets holding the GitHub App that mints this channel's brand-repo token. Never the values."""
    app_id: EnvVarName
    private_key: EnvVarName


class ChannelConfig(Strict):
    kind: Literal["video-channel"]
    schema_version: Literal[1]
    id: ChannelId
    ops_repo: RepoName  # the repo holding the desk's video issues
    enabled: bool
    brand_repo: RepoName  # the repo whose build-video.yml the desk dispatches
    platforms: list[Platform] = Field(min_length=1)
    approval: ApprovalTarget
    pipeline: Literal["marketing", "learning"]  # no default: every channel says which kind of video it makes
    claims_pack: PackName  # a name the desk resolves; the package never reads the pack
    videos_per_week: PositiveInt  # Monday to Sunday, NZ time; a video posted to several platforms counts once
    synthetic_voice: bool  # no default: every channel says whether its narration is a synthetic voice
    evidence_required: bool  # no default: true means a build without its evidence artifact is refused
    meta_secrets: MetaSecretNames | None = None
    youtube_secrets: YouTubeSecretNames | None = None
    youtube_privacy: Literal["unlisted", "public"] = YOUTUBE_UNLISTED  # public reaches the Shorts feed; unlisted never
    # Live only when this AND the desk's PUBLISH_LIVE are true; otherwise every publish is a dry run.
    publish_live: bool = False
    max_seconds: PositiveInt | None = None  # a build longer than this is refused and never posted
    app_secrets: AppSecretNames | None = None  # unset: the desk mints the brand-repo token its own way

    def approval_channel(self, labels: list[str] | None = None) -> str:
        """The one Slack channel the card is posted in and its decision accepted from. Slack approval only."""
        if not isinstance(self.approval, SlackApproval):
            raise TypeError(f"channel {self.id} is approved by {self.approval.kind}, not in a Slack channel")
        return self.approval.channel_id

    @property
    def secret_prefix(self) -> str:
        return self.id.upper().replace("-", "_") + "_"

    @model_validator(mode="after")
    def cross_checks(self):
        if len(set(self.platforms)) != len(self.platforms):
            raise ValueError("platforms lists a platform twice")
        if {FACEBOOK, INSTAGRAM} & set(self.platforms) and self.meta_secrets is None:
            raise ValueError("platforms has facebook or instagram but meta_secrets is missing")
        if YOUTUBE in self.platforms and self.youtube_secrets is None:
            raise ValueError("platforms has youtube but youtube_secrets is missing")
        if YOUTUBE not in self.platforms and self.youtube_privacy != YOUTUBE_UNLISTED:
            raise ValueError("youtube_privacy is set but platforms has no youtube")
        limit = reel_max_seconds(self.platforms)
        if self.max_seconds is not None and self.max_seconds > limit:
            raise ValueError(f"max_seconds {self.max_seconds} is over the {limit} s every platform of this channel "
                             "takes; it can only tighten that limit")
        for secrets in (self.meta_secrets, self.youtube_secrets, self.app_secrets):
            for name in (secrets.model_dump().values() if secrets else ()):
                if not name.startswith(self.secret_prefix):
                    raise ValueError(f"secret name {name} must start with {self.secret_prefix}, so one channel's run "
                                     "never reads another's accounts")
        if self.enabled and REPO_PLACEHOLDER_OWNER in {self.brand_repo.split("/")[0], self.ops_repo.split("/")[0]}:
            raise ValueError("a repo is still a REPLACEME placeholder; create it before enabling")
        if self.enabled and _placeholder_approval(self.approval):
            raise ValueError("approval ids are still placeholders; fill them in before enabling")
        for text in _strings(self.model_dump()):
            if SECRET_SHAPES.search(text):
                raise ValueError("a value looks like a secret; secrets are named by env var, never written here")
        return self


def _placeholder_approval(approval) -> bool:
    if isinstance(approval, SlackApproval):
        return bool(SLACK_ID_PLACEHOLDERS & {approval.channel_id, *approval.approvers})
    return approval.approver == LOGIN_PLACEHOLDER


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _raw(config_id: str, directory: Path) -> dict:
    raw = yaml.safe_load((directory / f"{config_id}.yaml").read_text())
    if not isinstance(raw, dict):
        raise TypeError(f"{config_id}.yaml is not a mapping")
    return raw


def load_channel(channel_id: str, directory: Path) -> ChannelConfig:
    config = ChannelConfig.model_validate(_raw(channel_id, directory))
    if config.id != channel_id:
        raise ValueError(f"id {config.id!r} does not match filename {channel_id!r}.yaml")
    return config


def channel_ids(directory: Path) -> list[str]:
    """The ids of the channel files in `directory`; other yaml files there are left alone."""
    return [path.stem for path in sorted(directory.glob("*.yaml")) if _raw(path.stem, directory).get("kind") == CHANNEL_KIND]
