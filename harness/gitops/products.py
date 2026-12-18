"""Product repos: one git repo per product, written only by the harness bot (PLAN.md D7, Appendix A).

``ensure_product_repo(product_id, rehearsal=...)`` returns a ``ProductRepo`` with a local workspace at
``$WORKDIR/products/<product_id>/ws/`` whose ``origin`` is the product's remote. The remote depends on
the backend:

* ``github``: a PRIVATE repo ``<GH_ORG>/<name>`` created by the ``vdh-harness`` GitHub App. Issues are
  GitHub issues; the commit trailer reads ``Issue: #N``. Pushes use the installation token through
  ``GIT_ASKPASS`` (never stored in ``.git/config``).
* ``local``: no network. The remote is a bare repo ``$WORKDIR/git-remotes/<name>.git``. Issues are
  files ``issues/NNNN-<slug>.md`` plus ``issues/index.jsonl`` in the product repo; the trailer reads
  ``Issue: issues/0003``. Used by tests and whenever GitHub is not configured.
* ``plain``: the sandbox remote ``SIMHOURS_GIT_REMOTE`` (``<remote>/<name>.git`` for a base URL, or
  branch ``products/<name>`` when the remote is a single ``.git`` repo). Issues as in ``local``.

The backend is ``VDH_GIT_BACKEND`` (``github`` | ``local`` | ``plain``). ``auto`` (default) picks
``plain`` in the sandbox profile, ``github`` when the GitHub App settings are complete, else ``local``.

``name`` is ``product_id``, prefixed ``rehearsal-`` for rehearsals, so rehearsal repos never collide
with the repos graded on Friday.

Every commit is made by the bot (author = committer) with the trailers ``Issue:``, ``Harness-Run:``
and ``Stage-Run:``; ``commit`` refuses to run without them (PLAN.md D5 invariant 4).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from harness.config import Settings, get_settings
from harness.gitops.github_app import BotIdentity, GitHubApp, GitHubError, commit_env, git
from harness.jsonutil import iso, utcnow

log = logging.getLogger("vdh.github")

BackendName = Literal["github", "local", "plain"]
REQUIRED_TRAILERS = ("Issue", "Harness-Run", "Stage-Run")
LOCAL_IDENTITY = BotIdentity(name="vdh-harness[bot]", email="vdh-harness[bot]@users.noreply.local")


class CommitRefused(RuntimeError):
    """A commit was refused before touching git (missing trailer, Friday guard)."""


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    ref: str  # trailer value: "#7" (github) or "issues/0007" (file backends)
    url: str | None = None


def repo_name(product_id: str, rehearsal: bool) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,80}", product_id):
        raise ValueError(f"product_id {product_id!r} is not a safe repo name")
    return f"rehearsal-{product_id}" if rehearsal else product_id


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:48] or "issue"


# ------------------------------------------------------------------------------- backends ---------
class GitBackend(Protocol):
    name: BackendName
    identity: BotIdentity

    def ensure_remote(self, repo: str, description: str) -> str:
        """Create the remote if needed; return its display URL (no credentials)."""

    def fetch_url(self, repo: str) -> str: ...

    def branch(self, repo: str) -> str: ...

    def token(self) -> str | None: ...

    def open_issue(self, repo: str, ws: Path, title: str, body: str, labels: list[str]) -> Issue: ...


class GitHubBackend:
    name: BackendName = "github"

    def __init__(self, app: GitHubApp):
        self.app = app
        self._identity: BotIdentity | None = None

    @property
    def identity(self) -> BotIdentity:
        if self._identity is None:
            self._identity = self.app.identity()
        return self._identity

    def ensure_remote(self, repo: str, description: str) -> str:
        """Product repos are public from the start (graders read them; ``VDH_PRODUCT_REPOS_PUBLIC=0`` keeps
        them private). Rehearsal repos stay private."""
        private = repo.startswith("rehearsal-") or os.environ.get("VDH_PRODUCT_REPOS_PUBLIC", "1") != "1"
        try:
            info = self.app.request("GET", f"/repos/{self.app.org}/{repo}")
            if bool(info.get("private", False)) != private:
                self.app.request("PATCH", f"/repos/{self.app.org}/{repo}", json={"private": private})
        except GitHubError as e:
            if e.status != 404:
                raise
            self.app.create_repo(repo, private=private, description=description)
        return f"https://github.com/{self.app.org}/{repo}"

    def fetch_url(self, repo: str) -> str:
        return self.app.https_url(repo)  # username only; the token comes from askpass

    def branch(self, repo: str) -> str:
        return "main"

    def token(self) -> str | None:
        return self.app.token()

    def open_issue(self, repo: str, ws: Path, title: str, body: str, labels: list[str]) -> Issue:
        out = self.app.create_issue(repo, title, body, labels)
        return Issue(number=int(out["number"]), title=title, ref=f"#{out['number']}", url=out.get("html_url"))


class FileIssuesMixin:
    """Issues as files inside the product repo (``issues/NNNN-<slug>.md`` + ``issues/index.jsonl``)."""

    def open_issue(self, repo: str, ws: Path, title: str, body: str, labels: list[str]) -> Issue:
        d = ws / "issues"
        d.mkdir(parents=True, exist_ok=True)
        index = d / "index.jsonl"
        n = 1 + sum(1 for line in index.read_text().splitlines() if line.strip()) if index.exists() else 1
        ref = f"issues/{n:04d}"
        fname = f"{n:04d}-{_slug(title)}.md"
        lab = ", ".join(labels) if labels else "-"
        (d / fname).write_text(f"# {title}\n\nLabels: {lab}\nOpened: {iso(utcnow())}\n\n{body.rstrip()}\n")
        rec = {"number": n, "ref": ref, "title": title, "labels": labels, "file": fname, "opened_at": iso(utcnow())}
        with index.open("a") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        return Issue(number=n, title=title, ref=ref, url=None)


class LocalBackend(FileIssuesMixin):
    name: BackendName = "local"

    def __init__(self, remotes_dir: Path, identity: BotIdentity = LOCAL_IDENTITY):
        self.remotes_dir = Path(remotes_dir)
        self.identity = identity

    def ensure_remote(self, repo: str, description: str) -> str:
        bare = self.remotes_dir / f"{repo}.git"
        if not (bare / "HEAD").exists():
            bare.mkdir(parents=True, exist_ok=True)
            git(["init", "-q", "--bare", "-b", "main", str(bare)], self.remotes_dir)
            (bare / "description").write_text(description + "\n")
        return str(bare)

    def fetch_url(self, repo: str) -> str:
        return str(self.remotes_dir / f"{repo}.git")

    def branch(self, repo: str) -> str:
        return "main"

    def token(self) -> str | None:
        return None


class PlainRemoteBackend(FileIssuesMixin):
    """Sandbox: ``SIMHOURS_GIT_REMOTE``. Credentials, if any, are in the URL and are redacted in errors."""

    name: BackendName = "plain"

    def __init__(self, remote: str, identity: BotIdentity = LOCAL_IDENTITY):
        self.remote = remote.rstrip("/")
        self.single = self.remote.endswith(".git")
        self.identity = identity

    def ensure_remote(self, repo: str, description: str) -> str:
        return _redact(self.fetch_url(repo))

    def fetch_url(self, repo: str) -> str:
        return self.remote if self.single else f"{self.remote}/{repo}.git"

    def branch(self, repo: str) -> str:
        return f"products/{repo}" if self.single else "main"

    def token(self) -> str | None:
        return None


def _redact(url: str) -> str:
    return re.sub(r"://[^/@]+@", "://***@", url)


def backend_from_settings(s: Settings | None = None) -> GitBackend:
    import os

    s = s or get_settings()
    choice = (os.environ.get("VDH_GIT_BACKEND") or "auto").lower()
    if choice == "auto":
        if s.vdh_profile == "sandbox" and s.simhours_git_remote:
            choice = "plain"
        elif not s.problems_for("github"):
            choice = "github"
        else:
            choice = "local"
    if choice == "github":
        probs = s.problems_for("github")
        if probs:
            raise GitHubError("github backend: " + "; ".join(probs))
        return GitHubBackend(GitHubApp(s.gh_app_id, s.gh_app_private_key_path, s.gh_org))  # type: ignore[arg-type]
    if choice == "plain":
        if not s.simhours_git_remote:
            raise GitHubError("plain backend: SIMHOURS_GIT_REMOTE is not set")
        return PlainRemoteBackend(s.simhours_git_remote)
    if choice == "local":
        return LocalBackend(s.workdir / "git-remotes")
    raise ValueError(f"VDH_GIT_BACKEND={choice!r}: expected github, local, plain or auto")


# ------------------------------------------------------------------------------- product repo -----
@dataclass
class ProductRepo:
    product_id: str
    name: str
    ws: Path
    backend: GitBackend
    url: str
    issues: list[Issue] = field(default_factory=list)

    # .................................................................... git plumbing ........
    def _git(self, args: list[str], *, net: bool = False, check: bool = True, env: dict[str, str] | None = None):
        tries = 4 if net else 1  # push/fetch are safe to repeat; a network blip must not fail an order
        for attempt in range(tries):
            tok = self.backend.token() if net else None
            try:
                return git(args, self.ws, token=tok, env=env, check=check)
            except GitHubError as e:
                err = GitHubError(_redact(str(e)), status=e.status)
                if attempt + 1 == tries:
                    raise err from None
                log.warning("git %s failed (%s); retry %d", args[0], str(err)[:200], attempt + 1)
                time.sleep(5 * 2**attempt)
        raise AssertionError("unreachable")

    def head(self) -> str | None:
        p = self._git(["rev-parse", "--verify", "-q", "HEAD"], check=False)
        return p.stdout.strip() or None

    # .................................................................... issues ..............
    def open_issue(self, title: str, body: str, labels: list[str] | None = None) -> Issue:
        issue = self.backend.open_issue(self.name, self.ws, title, body, list(labels or []))
        self.issues.append(issue)
        return issue

    # .................................................................... commits .............
    def commit(
        self,
        message: str,
        *,
        issue_ref: str,
        harness_run_id: str,
        stage_run_id: str,
        paths: list[str | Path] | None = None,
        trailers: dict[str, str] | None = None,
        closes: bool = False,
        order_received_at: datetime | None = None,
        friday_cutoff: datetime | None = None,
        allow_empty: bool = False,
    ) -> str | None:
        """Stage ``paths`` (``None`` = everything) and commit as the bot with the required trailers.

        Returns the new commit sha, or ``None`` when there was nothing to commit (and not
        ``allow_empty``). Raises ``CommitRefused`` for a missing trailer or the Friday guard."""
        values = {"Issue": issue_ref, "Harness-Run": harness_run_id, "Stage-Run": stage_run_id}
        for k in REQUIRED_TRAILERS:
            if not values[k] or not str(values[k]).strip():
                raise CommitRefused(f"commit refused: trailer {k!r} is empty")
        cutoff = friday_cutoff or get_settings().friday_cutoff
        if order_received_at is not None and order_received_at >= cutoff and utcnow() < cutoff:
            raise CommitRefused(
                f"commit refused (Friday guard): order received {iso(order_received_at)} but the local clock "
                f"is before the cutoff {iso(cutoff)}"
            )
        subject_body = message.rstrip()
        lines = [f"{k}: {v}" for k, v in values.items()]
        lines += [f"{k}: {v}" for k, v in (trailers or {}).items()]
        if closes and issue_ref.startswith("#"):
            lines.append(f"Closes {issue_ref}")
        full = f"{subject_body}\n\n" + "\n".join(lines) + "\n"
        if paths is None:
            self._git(["add", "-A"])
        else:
            self._git(["add", "-A", "--", *[str(p) for p in paths]])
        staged = self._git(["diff", "--cached", "--quiet"], check=False).returncode != 0
        if not staged and not allow_empty:
            return None
        args = ["commit", "-q", "--no-verify", "--cleanup=verbatim", "-F", "-"]
        if allow_empty:
            args.insert(1, "--allow-empty")
        _git_stdin(self.ws, args, full, env=commit_env(self.backend.identity))
        return self.head()

    def push(self) -> str:
        """Push HEAD to the remote branch. Returns the pushed sha."""
        sha = self.head()
        if sha is None:
            raise GitHubError("nothing to push: the repo has no commits")
        branch = self.backend.branch(self.name)
        self._git(["push", "-q", self.backend.fetch_url(self.name), f"HEAD:refs/heads/{branch}"], net=True)
        return sha

    def commit_url(self, sha: str) -> str | None:
        if self.backend.name == "github":
            return f"{self.url}/commit/{sha}"
        return None


def _git_stdin(cwd: Path, args: list[str], stdin: str, env: dict[str, str]) -> None:
    import os
    import subprocess

    base = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "LC_ALL": "C",
        **env,
    }
    p = subprocess.run(
        ["git", "-c", "credential.helper=", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=base,
        input=stdin,
        capture_output=True,
        text=True,
    )
    if p.returncode != 0:
        raise GitHubError(f"git {args[0]} failed: {(p.stderr or p.stdout).strip()[:500]}")


def ensure_product_repo(
    product_id: str,
    rehearsal: bool,
    *,
    backend: GitBackend | None = None,
    workdir: Path | None = None,
    description: str = "",
) -> ProductRepo:
    """Create (or reuse) the product's remote repo and its local workspace. Idempotent."""
    s = get_settings()
    backend = backend or backend_from_settings(s)
    workdir = Path(workdir or s.workdir)
    name = repo_name(product_id, rehearsal)
    ws = workdir / "products" / product_id / "ws"
    desc = description or f"VDH product {product_id}{' (rehearsal)' if rehearsal else ''}; commits by the harness bot"
    url = backend.ensure_remote(name, desc)
    repo = ProductRepo(product_id=product_id, name=name, ws=ws, backend=backend, url=url)
    if not (ws / ".git").exists():
        ws.mkdir(parents=True, exist_ok=True)
        git(["init", "-q", "-b", "main"], ws)
        # if the remote already has history (re-created workspace), continue from it
        branch = backend.branch(name)
        fetched = repo._git(["fetch", "-q", backend.fetch_url(name), f"refs/heads/{branch}"], net=True, check=False)
        if fetched.returncode == 0:
            repo._git(["reset", "-q", "--hard", "FETCH_HEAD"])
    # origin without credentials, for humans; pushes always pass the URL explicitly
    if backend.name == "github":
        display = f"{url}.git"
    elif backend.name == "local":
        display = backend.fetch_url(name)
    else:
        display = _redact(backend.fetch_url(name))
    if repo._git(["remote", "get-url", "origin"], check=False).returncode == 0:
        repo._git(["remote", "set-url", "origin", display])
    else:
        repo._git(["remote", "add", "origin", display])
    return repo


def remove_workspace(product_id: str, *, workdir: Path | None = None) -> None:
    """Delete the local workspace only (never the remote repo)."""
    ws = Path(workdir or get_settings().workdir) / "products" / product_id / "ws"
    if ws.exists():
        shutil.rmtree(ws)
