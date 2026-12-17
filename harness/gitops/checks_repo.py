"""Holdout checks repo, written only by the examiner identity (PLAN.md D6.1, D7).

``publish_checks(product_id, paths)`` copies check files into a clone of ``GH_CHECKS_REPO`` kept in
``$WORKDIR/examiner/_checks_repo`` (mode 0700, never mounted into a builder jail), commits them as
``vdh-examiner[bot]`` under ``<subdir>/<product_id>/`` and pushes.

The examiner app is a separate GitHub App installed only on the checks repo, so the harness app (and
anything it builds) cannot read it. In ``local`` mode (no network) the remote is a bare repo at
``$WORKDIR/examiner/checks-remote.git``.

The harness app token is never used here, and the examiner token never reaches a child env other
than git's askpass.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from harness.config import Settings, get_settings
from harness.gitops.github_app import BotIdentity, GitHubApp, GitHubError, commit_env, git
from harness.gitops.products import _git_stdin

LOCAL_EXAMINER = BotIdentity(name="vdh-examiner[bot]", email="vdh-examiner[bot]@users.noreply.local")


@dataclass(frozen=True)
class PublishResult:
    commit_sha: str | None  # None: nothing changed
    files: list[str]  # repo-relative paths
    remote: str  # display URL, no credentials
    mode: str


class ChecksRepo:
    def __init__(
        self,
        *,
        mode: str,
        clone_dir: Path,
        fetch_url: str,
        display: str,
        identity: BotIdentity,
        app: GitHubApp | None = None,
    ):
        self.mode, self.clone_dir, self.fetch_url, self.display = mode, Path(clone_dir), fetch_url, display
        self.identity, self.app = identity, app

    def _token(self) -> str | None:
        return self.app.token() if self.app is not None else None

    def _git(self, args: list[str], *, net: bool = False, check: bool = True):
        return git(args, self.clone_dir, token=self._token() if net else None, check=check)

    def sync(self) -> None:
        """Create or update the local clone from the remote's ``main``."""
        if not (self.clone_dir / ".git").exists():
            self.clone_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.clone_dir, 0o700)
            git(["init", "-q", "-b", "main"], self.clone_dir)
        p = self._git(["fetch", "-q", self.fetch_url, "refs/heads/main"], net=True, check=False)
        if p.returncode == 0:
            self._git(["reset", "-q", "--hard", "FETCH_HEAD"])

    def publish(
        self, product_id: str, paths: list[Path], *, base: Path | None = None, subdir: str = "checks", message: str = ""
    ) -> PublishResult:
        if not paths:
            raise ValueError("publish_checks: no paths")
        self.sync()
        paths = [Path(p).resolve() for p in paths]
        base = Path(base).resolve() if base else Path(os.path.commonpath([p.parent for p in paths]))
        dest_root = self.clone_dir / subdir / product_id
        rel_files = []
        for p in paths:
            if not p.is_file():
                raise FileNotFoundError(p)
            rel = p.relative_to(base)
            dst = dest_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
            rel_files.append(str(dst.relative_to(self.clone_dir)))
        self._git(["add", "-A", "--", *rel_files])
        if self._git(["diff", "--cached", "--quiet"], check=False).returncode == 0:
            return PublishResult(None, rel_files, self.display, self.mode)
        msg = message or f"checks({product_id}): publish {len(rel_files)} file(s)"
        _git_stdin(
            self.clone_dir, ["commit", "-q", "--no-verify", "-F", "-"], msg + "\n", env=commit_env(self.identity)
        )
        sha = self._git(["rev-parse", "HEAD"]).stdout.strip()
        self._git(["push", "-q", self.fetch_url, "HEAD:refs/heads/main"], net=True)
        return PublishResult(sha, rel_files, self.display, self.mode)


def checks_repo_from_settings(s: Settings | None = None, *, mode: str | None = None) -> ChecksRepo:
    s = s or get_settings()
    examiner_dir = s.workdir / "examiner"
    examiner_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(examiner_dir, 0o700)
    mode = (mode or os.environ.get("VDH_GIT_BACKEND") or "auto").lower()
    if mode == "auto":
        mode = "github" if (s.gh_examiner_app_id and s.gh_examiner_private_key_path) else "local"
    if mode == "github":
        if not (s.gh_examiner_app_id and s.gh_examiner_private_key_path):
            raise GitHubError("checks repo: GH_EXAMINER_APP_ID / GH_EXAMINER_PRIVATE_KEY_PATH are not set")
        owner, repo = s.checks_repo_ref()
        app = GitHubApp(s.gh_examiner_app_id, s.gh_examiner_private_key_path, owner, installation_repo=(owner, repo))
        return ChecksRepo(
            mode="github",
            clone_dir=examiner_dir / "_checks_repo",
            fetch_url=app.https_url(repo),
            display=f"https://github.com/{owner}/{repo}",
            identity=app.identity(),
            app=app,
        )
    # local / plain: a bare repo inside the examiner dir (the sandbox has no separate checks remote)
    bare = examiner_dir / "checks-remote.git"
    if not (bare / "HEAD").exists():
        bare.mkdir(parents=True, exist_ok=True)
        git(["init", "-q", "--bare", "-b", "main", str(bare)], examiner_dir)
    return ChecksRepo(
        mode="local",
        clone_dir=examiner_dir / "_checks_repo",
        fetch_url=str(bare),
        display=str(bare),
        identity=LOCAL_EXAMINER,
    )


def publish_checks(
    product_id: str,
    paths: list[Path],
    *,
    base: Path | None = None,
    subdir: str = "checks",
    message: str = "",
    repo: ChecksRepo | None = None,
) -> PublishResult:
    """Push check files to the checks repo as the examiner. ``base`` keeps sub-paths (default: the
    common parent of ``paths``)."""
    return (repo or checks_repo_from_settings()).publish(product_id, paths, base=base, subdir=subdir, message=message)
