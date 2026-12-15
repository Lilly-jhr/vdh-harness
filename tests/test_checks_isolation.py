"""GH_CHECKS_REPO parsing, examiner installation lookup, and the holdout-isolation verdict (PLAN.md D6.1)."""

import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from harness.config import Settings
from harness.doctor import isolation_verdict, latest_verified, record_isolation
from harness.gitops.github_app import GitHubApp, GitHubError


def settings(monkeypatch, **env) -> Settings:
    for k in ("GH_ORG", "GH_CHECKS_REPO"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings(_env_file=None)


# ------------------------------------------------------------------ GH_CHECKS_REPO ----------------
def test_owner_repo_form_is_independent_of_gh_org(monkeypatch):
    s = settings(monkeypatch, GH_ORG="my-vdh-factory", GH_CHECKS_REPO="Lilly-jhr/vdh-checks")
    assert s.checks_repo_ref() == ("Lilly-jhr", "vdh-checks")


def test_bare_repo_defaults_to_gh_org(monkeypatch):
    s = settings(monkeypatch, GH_ORG="my-vdh-factory", GH_CHECKS_REPO="vdh-checks")
    assert s.checks_repo_ref() == ("my-vdh-factory", "vdh-checks")


def test_bare_repo_without_gh_org_is_a_github_problem(monkeypatch):
    s = settings(monkeypatch, GH_CHECKS_REPO="vdh-checks")
    with pytest.raises(ValueError, match="no owner"):
        s.checks_repo_ref()
    assert any("no owner" in p for p in s.problems_for("github"))


@pytest.mark.parametrize(
    "bad",
    [
        "Lilly-jhr/vdh-checks/extra",
        "https://github.com/Lilly-jhr/vdh-checks",
        "git@github.com:Lilly-jhr/vdh-checks.git",
        "",
        "/vdh-checks",
        "Lilly-jhr/",
        "-lilly/vdh-checks",
        "lilly-/vdh-checks",
        "lil--ly/vdh-checks",
        "Lilly-jhr/..",
        "Lilly-jhr/vdh checks",
        "a" * 40 + "/vdh-checks",
    ],
)
def test_invalid_formats_rejected_at_startup(monkeypatch, bad):
    with pytest.raises(ValidationError, match="GH_CHECKS_REPO"):
        settings(monkeypatch, GH_CHECKS_REPO=bad)


# ------------------------------------------------------------------ installation lookup ----------
@pytest.fixture
def key_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    p = tmp_path / "k.pem"
    p.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return p


def _recording_app(key_path, **kw) -> tuple[GitHubApp, list[str]]:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        if req.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 9})
        return httpx.Response(404, json={"message": "Not Found"})

    app = GitHubApp("1", key_path, api="https://gh.test", **kw)
    app._http = httpx.Client(transport=httpx.MockTransport(handler))
    return app, paths


def test_examiner_installation_resolved_via_repo_not_org(key_path):
    app, paths = _recording_app(key_path, org="Lilly-jhr", installation_repo=("Lilly-jhr", "vdh-checks"))
    assert app.installation_id() == 9
    assert paths == ["/repos/Lilly-jhr/vdh-checks/installation"]


def test_harness_installation_resolved_via_org(key_path):
    app, paths = _recording_app(key_path, org="my-vdh-factory")
    assert app.installation_id() == 9
    assert paths == ["/orgs/my-vdh-factory/installation"]


def test_github_error_carries_status(key_path):
    app, _ = _recording_app(key_path, org="my-vdh-factory")
    with pytest.raises(GitHubError) as e:
        app._app_get("/nope")
    assert e.value.status == 404


# ------------------------------------------------------------------ isolation verdict ------------
class FakeApp:
    """Answers GET /repos/... from a table: dict → 200 body; int → GitHubError with that status."""

    def __init__(self, table: dict[str, object]):
        self.table, self.calls = table, []

    def request(self, method: str, path: str):
        self.calls.append(path)
        r = self.table.get(path, 404)
        if isinstance(r, int):
            raise GitHubError(f"GET {path}: {r}", status=r)
        return r


REPO = "/repos/Lilly-jhr/vdh-checks"
META = {"full_name": "Lilly-jhr/vdh-checks", "private": True}


def verdict(harness: FakeApp, examiner: FakeApp | None):
    return isolation_verdict("Lilly-jhr", "vdh-checks", harness, examiner)


@pytest.mark.parametrize("status", [404, 403])
def test_verified_when_examiner_reads_and_harness_is_denied(status):
    v, lines = verdict(FakeApp({REPO: status}), FakeApp({REPO: META}))
    assert v == "verified"
    assert lines[-1][0] == "OK"


def test_unverified_without_examiner_and_harness_not_trusted():
    harness = FakeApp({})  # would 404 on anything
    v, lines = verdict(harness, None)
    assert v == "unverified"
    assert harness.calls == []  # a bare 404 is never taken as proof
    assert lines[0][0] == "WARN" and "UNVERIFIED" in lines[0][1]


def test_wrong_repo_name_is_unverified_not_a_false_pass():
    # The original bug: a malformed path 404s for BOTH apps; it must not read as "isolated".
    harness, examiner = FakeApp({}), FakeApp({})
    v, lines = verdict(harness, examiner)
    assert v == "unverified"
    assert harness.calls == []
    assert lines[0][0] == "FAIL"


def test_breach_when_harness_can_read():
    v, lines = verdict(FakeApp({REPO: META}), FakeApp({REPO: META}))
    assert v == "breach" and lines[-1][0] == "FAIL"


def test_breach_when_checks_repo_is_public():
    harness = FakeApp({REPO: 404})
    v, _ = verdict(harness, FakeApp({REPO: {**META, "private": False}}))
    assert v == "breach"
    assert harness.calls == []


def test_unverified_on_unexpected_harness_status():
    v, lines = verdict(FakeApp({REPO: 500}), FakeApp({REPO: META}))
    assert v == "unverified" and lines[-1][0] == "WARN"


def test_unverified_when_examiner_reads_a_different_repo():
    v, _ = verdict(FakeApp({REPO: 404}), FakeApp({REPO: {"full_name": "someone/else", "private": True}}))
    assert v == "unverified"


# ------------------------------------------------------------------ post-submission ----------------
PUBLIC = {**META, "private": False}


def test_public_repo_after_submission_needs_a_prior_verified_record():
    harness = FakeApp({REPO: PUBLIC})
    v, lines = isolation_verdict("Lilly-jhr", "vdh-checks", harness, FakeApp({REPO: PUBLIC}), post_submission=True)
    assert v == "unverified" and lines[-1][0] == "FAIL"
    assert harness.calls == []  # a public repo is readable by any token; probing proves nothing


def test_public_repo_after_submission_passes_with_prior_evidence(tmp_path):
    record_isolation(tmp_path, "Lilly-jhr/vdh-checks", "verified", [("OK", "x")], "build")
    prior = latest_verified(tmp_path, "lilly-jhr/VDH-checks")  # GitHub names are case-insensitive
    assert prior is not None
    v, lines = isolation_verdict(
        "Lilly-jhr",
        "vdh-checks",
        FakeApp({REPO: PUBLIC}),
        FakeApp({REPO: PUBLIC}),
        post_submission=True,
        prior_verified=prior,
    )
    assert v == "public_after_submission"
    assert prior["file"] in lines[-1][1]


def test_prior_record_must_be_for_the_same_repo_and_verified(tmp_path):
    record_isolation(tmp_path, "someone/else", "verified", [], "build")
    record_isolation(tmp_path, "Lilly-jhr/vdh-checks", "breach", [], "build")
    record_isolation(tmp_path, "Lilly-jhr/vdh-checks", "unverified", [], "build")
    assert latest_verified(tmp_path, "Lilly-jhr/vdh-checks") is None


def test_private_repo_with_post_submission_flag_is_checked_normally():
    v, _ = isolation_verdict(
        "Lilly-jhr", "vdh-checks", FakeApp({REPO: 404}), FakeApp({REPO: META}), post_submission=True
    )
    assert v == "verified"


def test_flag_does_not_excuse_a_harness_that_can_read_a_private_repo():
    v, _ = isolation_verdict(
        "Lilly-jhr", "vdh-checks", FakeApp({REPO: META}), FakeApp({REPO: META}), post_submission=True
    )
    assert v == "breach"


def test_evidence_record_shape(tmp_path):
    p = record_isolation(tmp_path, "Lilly-jhr/vdh-checks", "verified", [("OK", "fine")], "build")
    rec = json.loads(p.read_text())
    assert p.name.endswith("-verified.json")
    assert rec["checks_repo"] == "Lilly-jhr/vdh-checks" and rec["mode"] == "build"
    assert rec["lines"] == [{"status": "OK", "message": "fine"}]
