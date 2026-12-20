"""Export each Friday product repo's commits and issues from GitHub into evidence/products/<product>/.

For every commit: sha, author and committer (login and name), date, subject, and the trailers the harness
writes (Issue, Harness-Run, Stage-Run). For every issue: number, title, author login, created/closed times.
This shows, inside the harness repo, which identity made each repo, issue and commit (the harness's
GitHub App) and how each commit links to the ledger (`Stage-Run` = `stage_run_id` in ledger/stage_runs.jsonl).

Needs the `gh` CLI logged in with read access. Usage: python scripts/export_repo_provenance.py
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ORG = "my-vdh-factory"
TRAILER = re.compile(r"^(Issue|Harness-Run|Stage-Run):\s*(\S+)\s*$", re.M)


def gh(path: str) -> list[dict]:
    out = subprocess.run(["gh", "api", "--paginate", path], check=True, capture_output=True, text=True).stdout
    return json.loads(out.replace("][", ","))  # --paginate concatenates JSON arrays


def main() -> None:
    products = sorted(p.name for p in (ROOT / "evidence" / "products").iterdir() if p.is_dir())
    for pid in products:
        repo = json.loads(
            subprocess.run(["gh", "api", f"repos/{ORG}/{pid}"], capture_output=True, text=True).stdout or "{}"
        )
        if "id" not in repo:
            print(f"{pid}: no repo on GitHub")
            continue
        commits = []
        for c in gh(f"repos/{ORG}/{pid}/commits?per_page=100"):
            msg = c["commit"]["message"]
            commits.append(
                {
                    "sha": c["sha"],
                    "author_login": (c.get("author") or {}).get("login"),
                    "author_name": c["commit"]["author"]["name"],
                    "committer_login": (c.get("committer") or {}).get("login"),
                    "date": c["commit"]["author"]["date"],
                    "subject": msg.split("\n", 1)[0],
                    "trailers": dict(TRAILER.findall(msg)),
                }
            )
        issues = [
            {
                "number": i["number"],
                "title": i["title"],
                "author_login": i["user"]["login"],
                "created_at": i["created_at"],
                "closed_at": i.get("closed_at"),
            }
            for i in gh(f"repos/{ORG}/{pid}/issues?state=all&per_page=100")
        ]
        out = ROOT / "evidence" / "products" / pid / "github.json"
        out.write_text(
            json.dumps(
                {
                    "repo": repo["html_url"],
                    "owner": repo["owner"]["login"],
                    "owner_type": repo["owner"]["type"],
                    "created_at": repo["created_at"],
                    "visibility": repo.get("visibility"),
                    "commits": commits,
                    "issues": issues,
                },
                indent=1,
            )
            + "\n"
        )
        print(f"{pid}: {len(commits)} commits, {len(issues)} issues")


if __name__ == "__main__":
    main()
