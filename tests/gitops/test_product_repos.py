import json
from datetime import UTC, datetime, timedelta

import pytest

from harness.gitops.checks_repo import checks_repo_from_settings, publish_checks
from harness.gitops.github_app import GitHubError, git
from harness.gitops.products import (
    CommitRefused,
    GitHubBackend,
    LocalBackend,
    PlainRemoteBackend,
    ensure_product_repo,
    remove_workspace,
    repo_name,
)


@pytest.fixture
def local(tmp_path):
    return LocalBackend(tmp_path / "git-remotes"), tmp_path / "work"


def _log(path, ref="main"):
    return git(["log", "--format=%an <%ae>|%cn|%B%x00", ref], path).stdout


def test_repo_name_and_rehearsal_prefix():
    assert repo_name("halden-trail-3aaw2w", False) == "halden-trail-3aaw2w"
    assert repo_name("gitops-smoke", True) == "rehearsal-gitops-smoke"
    with pytest.raises(ValueError):
        repo_name("../evil", False)


def test_local_issue_commit_push_with_trailers(local):
    backend, wd = local
    repo = ensure_product_repo("acme-desk-1", rehearsal=True, backend=backend, workdir=wd)
    assert repo.ws == wd / "products" / "acme-desk-1" / "ws"
    assert repo.name == "rehearsal-acme-desk-1"
    issue = repo.open_issue("Mold v1.0.0", "defaults to confirm", ["mold"])
    assert issue.ref == "issues/0001"
    issue2 = repo.open_issue("Implement R1-R4", "rules", [])
    assert issue2.ref == "issues/0002"
    (repo.ws / "README.md").write_text("hello\n")
    sha = repo.commit(
        "feat: scaffold", issue_ref=issue.ref, harness_run_id="hr_1", stage_run_id="sr_1", trailers={"Order": "o-1"}
    )
    assert sha and len(sha) == 40
    assert repo.push() == sha
    bare = backend.remotes_dir / "rehearsal-acme-desk-1.git"
    log = _log(bare)
    assert "vdh-harness[bot]" in log
    for t in ("Issue: issues/0001", "Harness-Run: hr_1", "Stage-Run: sr_1", "Order: o-1"):
        assert t in log
    files = git(["ls-tree", "-r", "--name-only", "main"], bare).stdout.split()
    assert "README.md" in files and "issues/index.jsonl" in files
    idx = [json.loads(x) for x in (repo.ws / "issues" / "index.jsonl").read_text().splitlines()]
    assert [i["number"] for i in idx] == [1, 2]
    # nothing staged → no commit
    assert repo.commit("noop", issue_ref="issues/0001", harness_run_id="hr_1", stage_run_id="sr_2") is None


def test_commit_refuses_missing_trailers_and_friday_guard(local):
    backend, wd = local
    repo = ensure_product_repo("p2", rehearsal=False, backend=backend, workdir=wd)
    (repo.ws / "a.txt").write_text("x")
    with pytest.raises(CommitRefused, match="Stage-Run"):
        repo.commit("x", issue_ref="#1", harness_run_id="hr", stage_run_id="")
    with pytest.raises(CommitRefused, match="Issue"):
        repo.commit("x", issue_ref=" ", harness_run_id="hr", stage_run_id="sr")
    future = datetime.now(UTC) + timedelta(days=1)
    with pytest.raises(CommitRefused, match="Friday guard"):
        repo.commit(
            "x", issue_ref="#1", harness_run_id="hr", stage_run_id="sr", order_received_at=future, friday_cutoff=future
        )
    assert repo.head() is None


def test_idempotent_and_workspace_recreated_from_remote(local):
    backend, wd = local
    repo = ensure_product_repo("p3", rehearsal=False, backend=backend, workdir=wd)
    (repo.ws / "f.txt").write_text("1")
    sha = repo.commit("c1", issue_ref="issues/0001", harness_run_id="hr", stage_run_id="sr")
    repo.push()
    again = ensure_product_repo("p3", rehearsal=False, backend=backend, workdir=wd)
    assert again.head() == sha
    remove_workspace("p3", workdir=wd)
    fresh = ensure_product_repo("p3", rehearsal=False, backend=backend, workdir=wd)
    assert fresh.head() == sha and (fresh.ws / "f.txt").read_text() == "1"


def test_plain_remote_single_repo_uses_product_branch(tmp_path):
    bare = tmp_path / "all.git"
    git(["init", "-q", "--bare", "-b", "main", str(bare)], tmp_path)
    b = PlainRemoteBackend(str(bare))
    repo = ensure_product_repo("p4", rehearsal=False, backend=b, workdir=tmp_path / "w")
    (repo.ws / "x").write_text("x")
    repo.commit("c", issue_ref=repo.open_issue("t", "b").ref, harness_run_id="hr", stage_run_id="sr")
    repo.push()
    assert "products/p4" in git(["branch", "--list"], bare).stdout
    assert (
        PlainRemoteBackend("https://u:tok@git.example/base").ensure_remote("p", "")
        == "https://***@git.example/base/p.git"
    )


class FakeApp:
    org = "acme"

    def __init__(self, existing=None):
        self.existing = existing
        self.created = []
        self.issues = []
        self.patched = []

    def request(self, method, path, **kw):
        if method == "PATCH":
            self.patched.append(kw["json"])
            return {}
        if self.existing is None:
            raise GitHubError("nf", status=404)
        return self.existing

    def create_repo(self, name, private=True, description=""):
        self.created.append((name, private))

    def create_issue(self, repo, title, body, labels):
        self.issues.append((repo, title))
        return {"number": 7, "html_url": f"https://github.com/acme/{repo}/issues/7"}


def test_github_backend_repo_visibility_and_issue(tmp_path, monkeypatch):
    monkeypatch.delenv("VDH_PRODUCT_REPOS_PUBLIC", raising=False)
    app = FakeApp()
    b = GitHubBackend(app)  # type: ignore[arg-type]
    assert b.ensure_remote("rehearsal-x", "d") == "https://github.com/acme/rehearsal-x"
    assert b.ensure_remote("shop", "d") == "https://github.com/acme/shop"
    assert app.created == [("rehearsal-x", True), ("shop", False)]  # products public, rehearsals private
    issue = b.open_issue("rehearsal-x", tmp_path, "T", "B", [])
    assert issue.ref == "#7" and issue.url.endswith("/issues/7")
    # an existing repo is switched to the wanted visibility
    priv = FakeApp(existing={"private": True})
    GitHubBackend(priv).ensure_remote("x", "d")  # type: ignore[arg-type]
    assert priv.patched == [{"private": False}]
    pub = FakeApp(existing={"private": False})
    GitHubBackend(pub).ensure_remote("rehearsal-y", "d")  # type: ignore[arg-type]
    assert pub.patched == [{"private": True}]
    monkeypatch.setenv("VDH_PRODUCT_REPOS_PUBLIC", "0")
    app2 = FakeApp()
    GitHubBackend(app2).ensure_remote("shop", "d")  # type: ignore[arg-type]
    assert app2.created == [("shop", True)]


def test_publish_checks_local_as_examiner(tmp_path, monkeypatch):
    from harness.config import Settings

    monkeypatch.setenv("VDH_GIT_BACKEND", "local")
    s = Settings(_env_file=None, simhours_workdir=tmp_path / "work")
    src = tmp_path / "checks_src"
    (src / "tier1").mkdir(parents=True)
    (src / "tier1" / "C-R1-001.json").write_text('{"check_id":"C-R1-001"}')
    (src / "C-X.json").write_text("{}")
    repo = checks_repo_from_settings(s)
    res = publish_checks("acme-desk-1", [src / "tier1" / "C-R1-001.json", src / "C-X.json"], base=src, repo=repo)
    assert res.commit_sha and res.mode == "local"
    assert sorted(res.files) == ["checks/acme-desk-1/C-X.json", "checks/acme-desk-1/tier1/C-R1-001.json"]
    bare = tmp_path / "work" / "examiner" / "checks-remote.git"
    assert "vdh-examiner[bot]" in _log(bare)
    assert (tmp_path / "work" / "examiner").stat().st_mode & 0o777 == 0o700
    again = publish_checks("acme-desk-1", [src / "C-X.json"], base=src, repo=repo)
    assert again.commit_sha is None  # unchanged


def test_push_is_retried_after_a_network_failure(local, monkeypatch):
    import harness.gitops.products as products

    backend, wd = local
    repo = ensure_product_repo("acme-desk-net", rehearsal=True, backend=backend, workdir=wd)
    (repo.ws / "README.md").write_text("hello\n")
    sha = repo.commit("feat: scaffold", issue_ref="issues/0001", harness_run_id="hr_1", stage_run_id="sr_1")
    real, calls = products.git, []

    def flaky(args, cwd, **kw):
        calls.append(args[0])
        if args[0] == "push" and calls.count("push") == 1:
            raise GitHubError("git push: Could not resolve host: github.com")
        return real(args, cwd, **kw)

    monkeypatch.setattr(products, "git", flaky)
    monkeypatch.setattr(products.time, "sleep", lambda s: None)
    assert repo.push() == sha
    assert calls.count("push") == 2
