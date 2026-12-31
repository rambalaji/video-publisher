"""The one-time YouTube login script: no network, no browser, no real gh."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from video_publisher import youtube_login as login

REPO = "example/desk"

CLIENT = {"client_id": "id.apps.example", "client_secret": "s3cret-value",
          "auth_uri": "https://accounts.google.com/o/oauth2/auth",
          "token_uri": "https://oauth2.googleapis.com/token"}
REDIRECT = "http://127.0.0.1:5555/"


def write(tmp_path: Path, body) -> Path:
    path = tmp_path / "client.json"
    path.write_text(json.dumps(body))
    return path


def test_loads_a_desktop_client(tmp_path):
    assert login.load_client(write(tmp_path, {"installed": CLIENT}))["client_id"] == "id.apps.example"


@pytest.mark.parametrize("body", [
    {"web": CLIENT},  # wrong client type
    {"installed": {**CLIENT, "client_secret": ""}},
    {"installed": {**CLIENT, "token_uri": "https://evil.example/token"}},  # would send the secret elsewhere
    {"installed": {**CLIENT, "auth_uri": "https://evil.example/auth"}},
])
def test_refuses_a_client_file_it_should_not_use(tmp_path, body):
    with pytest.raises(login.LoginError):
        login.load_client(write(tmp_path, body))


def test_missing_client_file_says_where_it_looked(tmp_path):
    with pytest.raises(login.LoginError, match="nowhere.json"):
        login.load_client(tmp_path / "nowhere.json")


def test_auth_url_asks_only_for_upload_and_uses_pkce():
    url = login.authorisation_url(CLIENT, REDIRECT, "state-1", "challenge-1")
    query = parse_qs(urlparse(url).query)
    assert query["scope"] == ["https://www.googleapis.com/auth/youtube.upload"]
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    assert query["code_challenge"] == ["challenge-1"] and query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["state-1"] and query["redirect_uri"] == [REDIRECT]
    assert "s3cret-value" not in url


def test_callback_returns_the_code_for_the_right_state():
    assert login.code_from_callback("/?state=state-1&code=abc", "state-1") == "abc"


@pytest.mark.parametrize("path", [
    "/?state=other&code=abc",  # not our request
    "/?code=abc",
    "/?state=state-1&error=access_denied",
    "/?state=state-1",
])
def test_callback_refuses_anything_else(path):
    with pytest.raises(login.LoginError):
        login.code_from_callback(path, "state-1")


def test_exchange_returns_the_refresh_token():
    sent = {}

    def post(url, fields):
        sent.update(url=url, fields=fields)
        return {"refresh_token": "r-token", "access_token": "a-token"}

    assert login.exchange(CLIENT, "abc", REDIRECT, "verifier-1", post) == "r-token"
    assert sent["url"] == CLIENT["token_uri"] and sent["fields"]["code_verifier"] == "verifier-1"


def test_exchange_without_a_refresh_token_fails_without_echoing_the_response():
    with pytest.raises(login.LoginError) as raised:
        login.exchange(CLIENT, "abc", REDIRECT, "v", lambda url, fields: {"access_token": "a-token"})
    assert "a-token" not in str(raised.value)


class Done:
    def __init__(self, returncode=0):
        self.returncode = returncode


def test_secrets_go_to_gh_on_stdin_never_on_the_command_line():
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return Done()

    login.store_secrets(CLIENT, "r-token", "ch-test", REPO, run)
    assert [command[3] for command, _ in calls] == [
        "CH_TEST_YOUTUBE_CLIENT_ID", "CH_TEST_YOUTUBE_CLIENT_SECRET", "CH_TEST_YOUTUBE_REFRESH_TOKEN"]
    assert [kwargs["input"] for _, kwargs in calls] == ["id.apps.example", "s3cret-value", "r-token"]
    for command, _ in calls:
        assert command[4:6] == ["--repo", REPO]
        assert not {"s3cret-value", "r-token"} & set(command)


def test_an_empty_value_is_never_stored():
    calls = []
    with pytest.raises(login.LoginError):
        login.store_secrets(CLIENT, "", "ch-test", REPO, lambda command, **kwargs: calls.append(command) or Done())
    assert calls == []


def test_a_gh_failure_names_the_secret_and_not_its_value():
    with pytest.raises(login.LoginError, match="YOUTUBE_CLIENT_ID") as raised:
        login.store_secrets(CLIENT, "r-token", "ch-test", REPO, lambda command, **kwargs: Done(1))
    assert "r-token" not in str(raised.value)


@pytest.mark.parametrize("project", ["ch-02", "brand-b"])
def test_each_id_gets_its_own_secret_names_and_client_file(project):
    calls = []
    login.store_secrets(CLIENT, "r-token", project, REPO, lambda command, **kwargs: calls.append(command[3]) or Done())
    prefix = project.upper().replace("-", "_")
    assert calls == [f"{prefix}_YOUTUBE_{end}" for end in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")]
    assert login.client_file(project).parts[-3:] == (".config", project, "youtube_client.json")


@pytest.mark.parametrize("project", ["", "../x", "Brand", "a b", "a;rm"])
def test_a_project_id_that_is_not_an_id_is_refused(project):
    with pytest.raises(login.LoginError, match="project"):
        login.client_file(project)


def test_unprefixed_stores_the_plain_names():
    calls = []
    login.store_secrets(CLIENT, "r-token", "first", REPO, lambda command, **kwargs: calls.append(command[3]) or Done(),
                        unprefixed=True)
    assert calls == ["YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"]


@pytest.mark.parametrize("repo", ["", "no-owner", "a/b/c", "a b/c", "a/b;rm"])
def test_a_repo_that_is_not_owner_and_name_is_refused_before_gh_runs(repo):
    calls = []
    with pytest.raises(login.LoginError, match="repo name"):
        login.store_secrets(CLIENT, "r-token", "ch-test", repo, lambda command, **kwargs: calls.append(command) or Done())
    assert calls == []


@pytest.mark.parametrize("argv", [["--project", "ch-test"], ["--repo", REPO], []])
def test_project_and_repo_are_both_required(argv):
    with pytest.raises(SystemExit):
        login.main(argv)
