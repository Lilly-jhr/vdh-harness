"""GitHub App identity for the harness (PLAN.md D7, P0.4).

The harness acts as ``<app-slug>[bot]``:

* an RS256 JWT (9 min) → an installation access token for the org (cached, refreshed 10 min early)
* REST calls (create repo, issues) with that token
* git pushes through ``GIT_ASKPASS``, so the token is never written into ``.git/config``, never sits
  in a remote URL, and never reaches a child process other than git itself

Two apps: ``vdh-harness`` (product repos, all repos in the org) and ``vdh-examiner`` (only the checks
repo). Builders never receive either token.
"""

from __future__ import annotations

import logging
import os
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jwt

API = "https://api.github.com"
HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

log = logging.getLogger("vdh.github")


class GitHubError(RuntimeError):
    """A GitHub API or git failure. ``status`` is the HTTP status when there was one."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class BotIdentity:
    name: str  # "<slug>[bot]"
    email: str  # "<user_id>+<slug>[bot]@users.noreply.github.com"


class GitHubApp:
    """One GitHub App installation.

    ``org`` is the account the app acts in (where it creates repos and issues). The installation is
    looked up with ``GET /orgs/{org}/installation`` by default. Pass ``installation_repo=(owner, repo)``
    for an app installed only on a single repo, possibly owned by a user rather than an org (e.g. the
    examiner on ``Lilly-jhr/vdh-checks``); the lookup is then ``GET /repos/{owner}/{repo}/installation``.
    """

    def __init__(
        self,
        app_id: str,
        private_key_path: Path,
        org: str,
        *,
        installation_repo: tuple[str, str] | None = None,
        api: str = API,
    ):
        self.app_id, self.org, self.api = str(app_id), org, api.rstrip("/")
        self.installation_repo = installation_repo
        self._key = Path(private_key_path).read_text()
        self._token: str | None = None
        self._token_exp = 0.0
        self._installation_id: int | None = None
        self._slug: str | None = None
        self._lock = threading.Lock()
        self._http = httpx.Client(timeout=30.0, headers=HEADERS)

    # -------------------------------------------------------------------- transport ------------
    def _send(self, method: str, url: str, **kw: Any) -> httpx.Response:
        """One HTTP call that survives network blips. A failed connect never reached GitHub, so it is
        retried for any method; a lost response (read timeout, dropped connection) only for GET, so a
        POST that may have landed is never sent twice."""
        for attempt in range(5):
            try:
                return self._http.request(method, url, **kw)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
                err: Exception = e
            except (httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError) as e:
                if method.upper() != "GET":
                    raise
                err = e
            log.warning(
                "github %s %s: %s; retry %d", method, url.removeprefix(self.api), type(err).__name__, attempt + 1
            )
            time.sleep(min(20, 2 * 2**attempt))
        raise err

    # -------------------------------------------------------------------- auth ------------------
    def _jwt(self) -> str:
        now = int(time.time())
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self._key, algorithm="RS256")

    def _app_get(self, path: str) -> Any:
        r = self._send("GET", self.api + path, headers={"Authorization": f"Bearer {self._jwt()}"})
        if r.status_code >= 400:
            raise GitHubError(f"GET {path}: {r.status_code} {r.text[:300]}", status=r.status_code)
        return r.json()

    @property
    def slug(self) -> str:
        if self._slug is None:
            self._slug = self._app_get("/app")["slug"]
        return self._slug

    def installation_id(self) -> int:
        if self._installation_id is None:
            if self.installation_repo is not None:
                owner, repo = self.installation_repo
                path = f"/repos/{owner}/{repo}/installation"
            else:
                path = f"/orgs/{self.org}/installation"
            self._installation_id = int(self._app_get(path)["id"])
        return self._installation_id

    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._token_exp - 600:
                return self._token
            r = self._send(
                "POST",
                f"{self.api}/app/installations/{self.installation_id()}/access_tokens",
                headers={"Authorization": f"Bearer {self._jwt()}"},
            )
            if r.status_code >= 400:
                raise GitHubError(f"installation token: {r.status_code} {r.text[:300]}", status=r.status_code)
            body = r.json()
            self._token = body["token"]
            self._token_exp = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")).timestamp()
            return self._token

    # -------------------------------------------------------------------- REST ------------------
    def request(self, method: str, path: str, *, json: Any = None, ok: tuple[int, ...] = (200, 201, 204)) -> Any:
        for attempt in range(4):
            r = self._send(method, self.api + path, json=json, headers={"Authorization": f"Bearer {self.token()}"})
            if r.status_code in ok:
                return r.json() if r.content else None
            if r.status_code >= 500 or r.status_code == 429:
                time.sleep(min(8, 0.5 * 2**attempt))
                continue
            raise GitHubError(f"{method} {path}: {r.status_code} {r.text[:300]}", status=r.status_code)
        raise GitHubError(f"{method} {path}: gave up after retries ({r.status_code})", status=r.status_code)

    def identity(self) -> BotIdentity:
        name = f"{self.slug}[bot]"
        uid = self.request("GET", f"/users/{name}")["id"]
        return BotIdentity(name=name, email=f"{uid}+{name}@users.noreply.github.com")

    def create_repo(self, name: str, *, private: bool = True, description: str = "") -> dict[str, Any]:
        return self.request(
            "POST",
            f"/orgs/{self.org}/repos",
            json={
                "name": name,
                "private": private,
                "description": description,
                "auto_init": False,
                "has_issues": True,
                "has_wiki": False,
                "has_projects": False,
            },
        )

    def delete_repo(self, name: str) -> None:
        self.request("DELETE", f"/repos/{self.org}/{name}")

    def create_issue(self, repo: str, title: str, body: str, labels: list[str] | None = None) -> dict[str, Any]:
        return self.request(
            "POST", f"/repos/{self.org}/{repo}/issues", json={"title": title, "body": body, "labels": labels or []}
        )

    def https_url(self, repo: str) -> str:
        # username only; the password (token) is supplied by GIT_ASKPASS at push time
        return f"https://x-access-token@github.com/{self.org}/{repo}.git"


# ------------------------------------------------------------------------ git with askpass ------
_ASKPASS = "#!/bin/sh\nprintf '%s' \"$VDH_GIT_TOKEN\"\n"


def git(
    args: list[str], cwd: Path, *, token: str | None = None, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run git with a minimal env. With ``token``, credentials come from a throwaway askpass script."""
    base = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "LC_ALL": "C",
    }
    base.update(env or {})
    askpass_dir = None
    try:
        if token:
            askpass_dir = tempfile.mkdtemp(prefix="vdh-askpass-")
            ap = Path(askpass_dir) / "askpass.sh"
            ap.write_text(_ASKPASS)
            ap.chmod(stat.S_IRWXU)
            base.update({"GIT_ASKPASS": str(ap), "VDH_GIT_TOKEN": token})
        proc = subprocess.run(
            ["git", "-c", "credential.helper=", *args], cwd=cwd, env=base, capture_output=True, text=True, check=False
        )
        if check and proc.returncode != 0:
            msg = (proc.stderr or proc.stdout).replace(token or "\0", "***")
            raise GitHubError(f"git {' '.join(args[:2])} failed: {msg.strip()[:500]}")
        return proc
    finally:
        if askpass_dir:
            for p in Path(askpass_dir).iterdir():
                p.unlink()
            os.rmdir(askpass_dir)


def commit_env(identity: BotIdentity) -> dict[str, str]:
    """Author = committer = the bot. Dates are always the real clock (no GIT_*_DATE overrides),
    which is part of the Friday-cutoff guard (PLAN.md D7)."""
    return {
        "GIT_AUTHOR_NAME": identity.name,
        "GIT_AUTHOR_EMAIL": identity.email,
        "GIT_COMMITTER_NAME": identity.name,
        "GIT_COMMITTER_EMAIL": identity.email,
    }


def now_utc() -> datetime:
    return datetime.now(UTC)
