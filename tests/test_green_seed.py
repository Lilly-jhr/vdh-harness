import subprocess

from harness.orders.service import green_seed


def _git(ws, *a):
    subprocess.run(["git", "-C", str(ws), *a], check=True, capture_output=True)


def _commit(ws, test_body, msg):
    (ws / "tests" / "test_x.py").write_text(f"def test_x():\n    assert {test_body}\n")
    _git(ws, "add", "-A")
    _git(ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)


def test_seed_is_the_newest_commit_whose_tests_pass(tmp_path):
    ws = tmp_path / "ws"
    (ws / "app" / "domain").mkdir(parents=True)
    (ws / "tests").mkdir()
    (ws / "app" / "domain" / "handlers.py").write_text("X = 1\n")
    _git(ws, "init", "-q", "-b", "main")
    _commit(ws, "True", "green")
    _commit(ws, "False", "red")
    seed = green_seed(ws, tmp_path / "seeds", "p1")
    assert seed.parent.name.startswith("p1@") and "assert True" in (seed / "tests" / "test_x.py").read_text()


def test_no_green_commit_falls_back_to_the_workspace(tmp_path):
    ws = tmp_path / "ws"
    (ws / "app" / "domain").mkdir(parents=True)
    (ws / "tests").mkdir()
    (ws / "app" / "domain" / "handlers.py").write_text("X = 1\n")
    _git(ws, "init", "-q", "-b", "main")
    _commit(ws, "False", "red")
    assert green_seed(ws, tmp_path / "seeds", "p1") == ws
