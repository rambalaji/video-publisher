"""GitHub Actions in a brand repo, behind one small interface so the build runner and publish are testable with a
fake. Uses the `gh` CLI with the brand-repo App token (BRAND_GH_TOKEN), never the desk's own token: that token can
start workflows in the brand repo and is minted for that one repo only."""
import json
import os
import subprocess
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

ENV_BRAND_TOKEN = "BRAND_GH_TOKEN"


class Actions(Protocol):
    def default_branch(self, repo: str) -> str: ...
    def dispatch(self, repo: str, workflow: str, ref: str, inputs: dict[str, str]) -> int | None:
        """Starts the workflow; returns the run id when GitHub reports it, else None."""
    def runs(self, repo: str, workflow: str, created_after: str) -> list[dict]:
        """workflow_dispatch runs of `workflow` created at or after this ISO time (see `run` for the fields)."""
    def run(self, repo: str, run_id: int) -> dict:
        """{id, display_title, path, event, status, conclusion, repository}."""
    def artifacts(self, repo: str, run_id: int) -> list[dict]:
        """{id, name, expired, size_in_bytes} for each artifact of that run."""
    def download(self, repo: str, artifact_id: int, dest: Path) -> None:
        """Writes the artifact's zip to `dest`."""


def _run_row(row: dict) -> dict:
    return {"id": row["id"], "display_title": row.get("display_title", ""), "path": row.get("path", ""),
            "event": row.get("event", ""), "status": row.get("status", ""), "conclusion": row.get("conclusion"),
            "repository": row.get("repository", {}).get("full_name", "")}


class GhActions:
    def __init__(self) -> None:
        token = os.environ.get(ENV_BRAND_TOKEN, "")
        if not token:
            raise RuntimeError(f"{ENV_BRAND_TOKEN} is not set; the brand repo cannot be reached")
        self._token = lambda: token

    def _api(self, path: str, *, method: str = "GET", stdin: str | None = None):
        args = ["gh", "api", path, "--method", method, *(["--input", "-"] if stdin is not None else [])]
        done = subprocess.run(args, input=stdin, capture_output=True, text=True, check=False,
                              env={**os.environ, "GH_TOKEN": self._token()})
        if done.returncode != 0:
            raise RuntimeError(f"gh api {path.split('?')[0]} failed: {done.stderr.strip()[:300]}")
        return json.loads(done.stdout) if done.stdout.strip() else None

    def default_branch(self, repo):
        return self._api(f"repos/{repo}")["default_branch"]

    def dispatch(self, repo, workflow, ref, inputs):
        body = self._api(f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}/dispatches", method="POST",
                         stdin=json.dumps({"ref": ref, "inputs": inputs, "return_run_details": True}))
        run_id = (body or {}).get("workflow_run_id")
        return run_id if isinstance(run_id, int) else None

    def runs(self, repo, workflow, created_after):
        data = self._api(f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}/runs"
                         f"?event=workflow_dispatch&created=%3E%3D{quote(created_after, safe='')}&per_page=100")
        return [_run_row(row) for row in data["workflow_runs"]]

    def run(self, repo, run_id):
        return _run_row(self._api(f"repos/{repo}/actions/runs/{run_id}"))

    def artifacts(self, repo, run_id):
        rows = self._api(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")["artifacts"]
        return [{"id": a["id"], "name": a["name"], "expired": a["expired"], "size_in_bytes": a["size_in_bytes"]}
                for a in rows]

    def download(self, repo, artifact_id, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as out:
            done = subprocess.run(["gh", "api", f"repos/{repo}/actions/artifacts/{artifact_id}/zip"], stdout=out,
                                  stderr=subprocess.PIPE, check=False, env={**os.environ, "GH_TOKEN": self._token()})
        if done.returncode != 0:
            raise RuntimeError(f"artifact download failed: {done.stderr.decode(errors='replace').strip()[:300]}")
