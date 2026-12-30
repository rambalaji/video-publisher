"""One-time YouTube login, run by hand by the owner on their own computer:
`python -m video_publisher.youtube_login --project <id> --repo <owner/name>`.

Run once per channel. Opens Google's consent screen for the Desktop client in ~/.config/<id>/youtube_client.json, asks
only to upload videos, and stores the client id, client secret and refresh token as GitHub secrets on `--repo`, named
<ID>_YOUTUBE_* (`--unprefixed`: YOUTUBE_*, for a desk's first, unprefixed account).
Values go to `gh` on stdin: never on a command line, on screen, in a file or in a log. Standard library only.
"""
import argparse
import base64
import hashlib
import http.server
import json
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

PROJECT_ID = re.compile(r"[a-z][a-z0-9-]{1,30}")
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SCOPE = "https://www.googleapis.com/auth/youtube.upload"
GOOGLE_HOSTS = ("accounts.google.com", "oauth2.googleapis.com")
LOOPBACK = "127.0.0.1"
WAIT_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 30
SECRET_SUFFIXES = ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN")
CLIENT_KEYS = ("client_id", "client_secret", "auth_uri", "token_uri")


class LoginError(Exception):
    """The login did not finish. The message holds no secret, code or token."""


def _checked(project: str) -> str:
    if not PROJECT_ID.fullmatch(project):
        raise LoginError(f"{project!r} is not a project id (lowercase letters, digits and dashes, such as ch-02)")
    return project


def _checked_repo(repo: str) -> str:
    if not REPO_NAME.fullmatch(repo):
        raise LoginError(f"{repo!r} is not a repo name (owner/name)")
    return repo


def secret_names(project: str, unprefixed: bool = False) -> tuple[str, ...]:
    """Must match the channel's youtube_secrets (ChannelConfig.secret_prefix + YOUTUBE_*)."""
    prefix = "" if unprefixed else _checked(project).upper().replace("-", "_") + "_"
    return tuple(prefix + suffix for suffix in SECRET_SUFFIXES)


def client_file(project: str) -> Path:
    return Path.home() / ".config" / _checked(project) / "youtube_client.json"


def load_client(path: Path) -> dict:
    try:
        client = json.loads(path.read_text()).get("installed")
    except FileNotFoundError:
        raise LoginError(f"no client file at {path}") from None
    except (ValueError, AttributeError):
        raise LoginError(f"{path} is not the JSON Google downloads") from None
    if not isinstance(client, dict) or not all(client.get(key) for key in CLIENT_KEYS):
        raise LoginError(f"{path} is not a Desktop app client (no complete 'installed' block)")
    for key in ("auth_uri", "token_uri"):
        address = urlparse(client[key])
        if address.scheme != "https" or address.hostname not in GOOGLE_HOSTS:
            raise LoginError(f"{key} in {path} does not point at Google; download the client again")
    return client


def authorisation_url(client: dict, redirect_uri: str, state: str, challenge: str) -> str:
    return client["auth_uri"] + "?" + urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})


def code_from_callback(path: str, state: str) -> str:
    query = parse_qs(urlparse(path).query)
    if query.get("state") != [state]:
        raise LoginError("the reply did not come from this login; run the script again")
    if "error" in query:
        raise LoginError("Google did not grant access; run the script again and approve it")
    if not query.get("code"):
        raise LoginError("Google sent no code")
    return query["code"][0]


def _post(url: str, fields: dict) -> dict:
    request = urllib.request.Request(url, data=urlencode(fields).encode(), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise LoginError(f"Google refused the token request: HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise LoginError(f"the token request failed ({type(exc).__name__})") from None


def exchange(client: dict, code: str, redirect_uri: str, verifier: str,
             post: Callable[[str, dict], dict] = _post) -> str:
    body = post(client["token_uri"], {
        "client_id": client["client_id"], "client_secret": client["client_secret"], "code": code,
        "code_verifier": verifier, "grant_type": "authorization_code", "redirect_uri": redirect_uri})
    token = body.get("refresh_token")
    if not token:
        raise LoginError("Google returned no refresh token; remove the app's access in your Google Account "
                         "and run the script again")
    return token


def store_secrets(client: dict, refresh_token: str, project: str, repo: str, run: Callable = subprocess.run,
                  unprefixed: bool = False) -> None:
    values = (client["client_id"], client["client_secret"], refresh_token)
    if not all(values):
        raise LoginError("a value is empty; nothing was stored")  # gh would accept an empty secret
    repo = _checked_repo(repo)
    for name, value in zip(secret_names(project, unprefixed), values, strict=True):
        done = run(["gh", "secret", "set", name, "--repo", repo], input=value, text=True)
        if done.returncode != 0:
            raise LoginError(f"gh could not store {name}; check `gh auth status`, then run the script again")


class _Callback(http.server.BaseHTTPRequestHandler):
    path_received: str | None = None

    def do_GET(self):
        if urlparse(self.path).path != "/":
            self.send_error(404)
            return
        type(self).path_received = self.path
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Done. Close this tab and go back to the terminal.")

    def log_message(self, *args):  # the request line holds the code; keep it off the screen
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Store one channel's YouTube upload login as repo secrets.")
    parser.add_argument("--project", required=True, help="channel or project id, e.g. ch-02")
    parser.add_argument("--repo", required=True, help="the repo that holds the secrets, owner/name")
    parser.add_argument("--unprefixed", action="store_true", help="store YOUTUBE_* without the id prefix")
    args = parser.parse_args(argv)
    project, repo = _checked(args.project), _checked_repo(args.repo)
    client = load_client(client_file(project))
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    with http.server.HTTPServer((LOOPBACK, 0), _Callback) as server:
        redirect_uri = f"http://{LOOPBACK}:{server.server_port}/"
        url = authorisation_url(client, redirect_uri, state, challenge)
        print(f"Sign in as the owner of the {project} channel and pick that channel. Opening your browser; "
              f"if nothing opens, paste this address into it:\n\n{url}\n")
        webbrowser.open(url)
        timed_out: list[bool] = []
        server.timeout = WAIT_SECONDS
        server.handle_timeout = lambda: timed_out.append(True)
        while _Callback.path_received is None and not timed_out:
            server.handle_request()
    if _Callback.path_received is None:
        raise LoginError("no reply from the browser in five minutes; run the script again")
    token = exchange(client, code_from_callback(_Callback.path_received, state), redirect_uri, verifier)
    store_secrets(client, token, project, repo, unprefixed=args.unprefixed)
    print(f"Stored {', '.join(secret_names(project, args.unprefixed))} on {repo}. Nothing was uploaded.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except LoginError as error:
        sys.exit(f"Login stopped: {error}")
    except KeyboardInterrupt:
        sys.exit("Login stopped.")
