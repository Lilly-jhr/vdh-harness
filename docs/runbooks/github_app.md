# Runbook: GitHub org + the two GitHub Apps (PLAN.md P0.4, D7)

The harness creates product repos, issues and commits as **its own identity** (`vdh-harness[bot]`).
The examiner pushes holdout checks as a **second identity** (`vdh-examiner[bot]`). **The harness app
must not be able to read the checks repo.** `vdh doctor github` verifies this.

## Layout we use (and why)

| Account | Holds | App installed |
|---|---|---|
| org `my-vdh-factory` (`GH_ORG`) | product repos created by the harness | `vdh-harness` on **All repositories** |
| user `Lilly-jhr` | `vdh-checks` (private) | `vdh-examiner` on **only** `vdh-checks` |

`vdh-harness` needs **All repositories** in the org. With "Only select repositories", a repo the app
creates through the API is not reliably added to its installation, so the next push or issue fails.
The evidence, checked 2026-12-15 (no official GitHub doc confirms auto-access; these are community
reports):
- [community discussion #210226](https://github.com/orgs/community/discussions/210226) (Oct–Dec 2026):
  - An org installation on "Only select repositories" created a repo with `POST /orgs/{org}/repos`
    (201), but the repo was then "not accessible to the installation" until an owner added it by hand.
  - A GitHub poster replied on 2026-11-03: "We've fixed this and you should see the change in prod
    now".
  - Reports from 2026-11-09 and 2026-11-17 (personal-account installations) still reproduced it:
    "Fresh installation tokens, including one with no permission reduction, cannot access the new
    repository."
  - The same thread reports that with `administration: write` (what `vdh-harness` uses) the new repo
    appeared in `GET /installation/repositories` within seconds. The failures were with the new
    `repository_creation: write` permission.
- [community discussion #72593](https://github.com/orgs/community/discussions/72593) (2023–2024): the
  accepted answer says a blank repo created by an app is added automatically. A 2024 reply says
  "Still running into this today, even when creating an empty repo".

So selected-repo auto-access is unreliable. With **All repositories**, new repos are covered by the
installation by definition. `vdh doctor github` re-checks this for *our* installation: it creates a
repo, then opens an issue and pushes to it with the app's token.
With All repositories, any checks repo *inside* the org would be readable by the harness. So the
checks repo lives on a different account where `vdh-harness` is not installed at all. That makes the
isolation hold at the GitHub permission level, not just by convention. Builders never hold a GitHub
token in any case.

Time: about 20 minutes, in a browser.

## 1. Organization
https://github.com/organizations/plan → **Free** → `my-vdh-factory`.

## 2. Checks repo (on the personal account, private, empty)
As `Lilly-jhr`: **New repository** → `vdh-checks` → **Private** → no README.

## 3. App 1: `vdh-harness` (owned by the org)
Org → **Settings → Developer settings → GitHub Apps → New GitHub App**
- Webhook: untick **Active**
- Repository permissions: Administration **Read and write**, Contents **Read and write**,
  Issues **Read and write**, Metadata read-only
- Where can it be installed: *Only on this account*
- Note the **App ID**. Generate a private key → `~/.config/vdh/harness.pem` (`chmod 600`). **Never
  put it in the repo.**
- **Install App** → `my-vdh-factory` → **All repositories**. Do **not** install it on `Lilly-jhr`.

## 4. App 2: `vdh-examiner` (owned by the personal account)
`Lilly-jhr` → **Settings → Developer settings → GitHub Apps → New GitHub App**
- Webhook: untick **Active**
- Repository permissions: Contents **Read and write**, Metadata read-only. **Nothing else.**
- Note the **App ID**. Private key → `~/.config/vdh/examiner.pem` (`chmod 600`)
- **Install App** → `Lilly-jhr` → **Only select repositories** → `vdh-checks`

## 5. Configure
`.env` (git-ignored):
```
GH_ORG=my-vdh-factory
GH_APP_ID=<harness app id>
GH_APP_PRIVATE_KEY_PATH=~/.config/vdh/harness.pem
GH_EXAMINER_APP_ID=<examiner app id>
GH_EXAMINER_PRIVATE_KEY_PATH=~/.config/vdh/examiner.pem
GH_CHECKS_REPO=Lilly-jhr/vdh-checks     # "<owner>/<repo>"; a bare "<repo>" means "<GH_ORG>/<repo>"
```
An invalid `GH_CHECKS_REPO` (URL, extra segments, spaces) stops the harness at startup.

## 6. Verify
```
uv run vdh doctor github
```
This has side effects: it creates, pushes to and deletes a throwaway `vdh-smoke-<ts>` repo in the org.

Expected output:
- `bot identity vdh-harness[bot] <…+vdh-harness[bot]@users.noreply.github.com>`
- issue opened, and commit pushed and authored, by `vdh-harness[bot]`; token found under `.git/`: False
- `examiner app can read private Lilly-jhr/vdh-checks`
  (the examiner's installation is found through `GET /repos/Lilly-jhr/vdh-checks/installation`)
- `harness app gets 404 on Lilly-jhr/vdh-checks: isolation verified`
- smoke repo deleted

How the isolation result is decided: the harness probe is trusted only **after** the examiner app
confirms the repo exists and is private. Otherwise a mistyped name would 404 for both apps and look
"isolated". The possible results:
- **verified**: as above.
- **breach**: the harness can read the repo, or the repo is public.
- **unverified**: the examiner is not configured or cannot read the repo, or the probe failed
  unexpectedly.

Only "verified" passes.

## 7. Evidence, and what to do at submission time

Every isolation check (`vdh doctor github` or the read-only `vdh doctor isolation`) writes
`runs/isolation/<UTC>-<verdict>.json`. Commit these files; CLAIMS.md cites them as evidence that the
checks were out of the harness's reach **while products were being built**.

Graders must be able to read `vdh-checks` (Final 3). Before submission, do this in order:
1. Run `uv run vdh doctor isolation` one last time **while the repo is still private**. It must
   report `verified` and write a `*-verified.json` record. Commit it.
2. Then grant graders access (collaborators) or make `vdh-checks` public.
3. From now on, use `uv run vdh doctor isolation --post-submission`.
   - A public checks repo passes as `public_after_submission` only if a saved `verified` record for
     the same repo exists, and the output names that file.
   - With no such record, it reports `unverified`.
   - Without `--post-submission`, a public checks repo is always a `breach`.
   - The flag never excuses a harness app that can read a *private* checks repo.
