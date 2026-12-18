import subprocess
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from harness.gitops.github_app import BotIdentity, GitHubApp, GitHubError, commit_env, git


@pytest.fixture
def app(tmp_path) -> tuple[GitHubApp, list[httpx.Request]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    kp = tmp_path / "app.pem"
    kp.write_bytes(pem)
    pub = key.public_key()
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        auth = req.headers["authorization"].removeprefix("Bearer ")
        p = req.url.path
        if p in ("/app", "/orgs/acme/installation") or p.endswith("/access_tokens"):
            claims = jwt.decode(auth, pub, algorithms=["RS256"])  # app endpoints get the JWT
            assert claims["iss"] == "123"
            if p == "/app":
                return httpx.Response(200, json={"slug": "vdh-harness"})
            if p == "/orgs/acme/installation":
                return httpx.Response(200, json={"id": 77})
            return httpx.Response(201, json={"token": "ghs_secret", "expires_at": "2099-01-01T00:00:00Z"})
        assert auth == "ghs_secret"  # REST calls use the installation token
        if p == "/users/vdh-harness[bot]":
            return httpx.Response(200, json={"id": 4242})
        if p == "/orgs/acme/repos":
            return httpx.Response(201, json={"name": "x"})
        if p == "/repos/acme/vdh-checks":
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(500)

    a = GitHubApp("123", kp, "acme", api="https://gh.test")
    a._http = httpx.Client(transport=httpx.MockTransport(handler), headers={})
    return a, seen


def test_token_flow_identity_and_caching(app):
    a, seen = app
    assert a.slug == "vdh-harness"
    ident = a.identity()
    assert ident == BotIdentity("vdh-harness[bot]", "4242+vdh-harness[bot]@users.noreply.github.com")
    a.create_repo("p1")
    a.create_repo("p2")
    token_mints = [r for r in seen if r.url.path.endswith("/access_tokens")]
    assert len(token_mints) == 1  # cached
    with pytest.raises(GitHubError, match="404"):
        a.request("GET", "/repos/acme/vdh-checks")


def test_git_push_with_askpass_leaves_no_token(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    wd = tmp_path / "wd"
    wd.mkdir()
    ident = BotIdentity("vdh-harness[bot]", "1+vdh-harness[bot]@users.noreply.github.com")
    git(["init", "-q", "-b", "main"], wd)
    (wd / "f.txt").write_text("x\n")
    git(["add", "f.txt"], wd)
    git(["commit", "-q", "-m", "feat: x\n\nIssue: #1\nHarness-Run: hr_1\nStage-Run: sr_1"], wd, env=commit_env(ident))
    git(["push", "-q", str(remote), "main"], wd, token="ghs_secret")
    author = git(["log", "-1", "--format=%an <%ae>|%(trailers:key=Stage-Run,valueonly)"], wd).stdout.strip()
    assert author.startswith("vdh-harness[bot] <1+vdh-harness[bot]@")
    assert author.endswith("sr_1")
    assert not any("ghs_secret" in f.read_text(errors="ignore") for f in Path(wd, ".git").rglob("*") if f.is_file())


def test_git_error_redacts_token(tmp_path):
    with pytest.raises(GitHubError) as e:
        git(["push", "-q", "https://x-access-token@127.0.0.1:1/nope.git", "main"], tmp_path, token="ghs_secret")
    assert "ghs_secret" not in str(e.value)


def _flaky(a: GitHubApp, exc: type[Exception], fails: int) -> list[str]:
    """Wrap the app's transport so the first `fails` calls raise `exc` (a network blip)."""
    inner, calls = a._http, []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(f"{req.method} {req.url.path}")
        if len(calls) <= fails:
            raise exc("blip", request=req)
        return inner.send(httpx.Request(req.method, req.url, headers=req.headers, content=req.content))

    a._http = httpx.Client(transport=httpx.MockTransport(handler), headers={})
    return calls


def test_connect_timeout_is_retried_so_a_blip_does_not_fail_the_order(app, monkeypatch):
    # The Friday check run failed an order on one ConnectTimeout while creating the product repo.
    monkeypatch.setattr("harness.gitops.github_app.time.sleep", lambda s: None)
    a, _ = app
    calls = _flaky(a, httpx.ConnectTimeout, fails=2)
    assert a.create_repo("p1") == {"name": "x"}
    assert calls[:2] == ["GET /orgs/acme/installation"] * 2


def test_lost_response_to_a_post_is_not_resent(app, monkeypatch):
    monkeypatch.setattr("harness.gitops.github_app.time.sleep", lambda s: None)
    a, _ = app
    a.token()  # token already minted, so the next call is the POST itself
    calls = _flaky(a, httpx.ReadTimeout, fails=1)
    with pytest.raises(httpx.ReadTimeout):
        a.create_repo("p1")
    assert calls == ["POST /orgs/acme/repos"]  # the repo may exist now; do not create it twice


def test_lost_response_to_a_get_is_retried(app, monkeypatch):
    monkeypatch.setattr("harness.gitops.github_app.time.sleep", lambda s: None)
    a, _ = app
    calls = _flaky(a, httpx.ReadTimeout, fails=1)
    assert a.slug == "vdh-harness"
    assert calls == ["GET /app", "GET /app"]
