# Verified Delivery Harness (VDH)

A software factory for Sim Hours (Factory contract v1). It takes a client's order, interviews the client's
people, writes a versioned **mold**, has a coding agent build the product app in its own git repository,
tests the build with checks that the builder cannot read, deploys it blue-green, and serves the app's live
traffic through one front door. Change orders take the same path and switch traffic without a pause.

What each part does and why: [DESIGN.md](DESIGN.md). What we claim and what is missing: [CLAIMS.md](CLAIMS.md).
Figures: [RESULTS.md](RESULTS.md) and [RELEASES.md](RELEASES.md), both generated from `ledger/`.

## Start it

Requirements: Linux, Python 3.12 with [uv](https://docs.astral.sh/uv/), `git`, `bwrap` (bubblewrap) for the
builder jail, and the Claude Code CLI logged in (see "Models" below).

```bash
uv sync
cp .env.example .env          # fill in the values; .env is git-ignored and never committed
uv run vdh doctor all         # settings, model endpoints, GitHub Apps, builder/examiner isolation
uv run pytest                 # harness tests
```

Run the front door (relay transport: no public URL needed; it polls Sim Hours for deliveries):

```bash
scripts/serve.sh        # starts `vdh serve` with the settings below; log in ~/.vdh/work/logs/serve.log
```

Settings used for the Friday runs (in `.env` or the environment): `VDH_PROFILE=local`,
`VDH_BUILD_MODE=kernel`, `VDH_PRODUCT_REPOS_PUBLIC=1`, `VDH_MAX_ORDER_USD=30`,
`VDH_READER_PROVIDER=openrouter` (from the second Friday run). A plain `vdh serve` without them builds in
template mode with the Qwen reader. On for runs 3–4 by default (each has an off switch):
- debrief feedback: `feedback/<client>/*.md` goes to the builder; `VDH_DEBRIEF_FEEDBACK=0` turns it off;
- discovery re-asks: earlier questions that drew a rule are asked again; `VDH_REASK_EARLIER=0`;
- client memory, seeded from a green commit: `VDH_CLIENT_MEMORY=0`. Then submit an order from Sim Hours; the harness
acknowledges it, and the order's progress is in `$SIMHOURS_WORKDIR/orders/<order_id>/events.jsonl`.

After a run:

```bash
uv run vdh ledger import-runtime                 # live apps' model calls -> ledger/model_calls.jsonl
uv run vdh export --sim-run <run_id>             # deliveries/<run_id>.jsonl and .md
uv run vdh report releases && uv run vdh report results
uv run vdh report results --check                # fails if RESULTS.md differs from a fresh render
uv run vdh ledger verify                         # hash chains and stage totals = sum of model calls
```

## Models and coding harnesses

Routing lives in [config/routing.yaml](config/routing.yaml) (profile `local`). Registered coding harnesses:
`claude_code` (Claude Code CLI, headless, inside `bwrap`), `native` (our own tool loop; sandbox profile, not
used in the graded runs), `direct` (one structured call, no tools), `none` (no model).

| route | harness | provider | model | used for |
|---|---|---|---|---|
| `mold` | claude_code | Claude Code CLI | opus | writing the mold from the interview |
| `implement`, `implement.change` | claude_code | Claude Code CLI | opus (sonnet before 2026-12-18) | building the app's domain code |
| interviewer | direct | DashScope (OpenAI-compatible) | qwen3.6-plus | asking the client's people questions |
| `examine` | direct | DashScope | qwen3.6-plus | writing the holdout checks (a different model family from the builder) |
| change classifier | direct | DashScope | qwen3.8-flash | reading a change order into mold parameters |
| app reader (runtime) | direct | DashScope qwen3.8-flash; OpenRouter `openai/gpt-4o-mini` from 2026-12-19 15:54 UTC | | reading free text in live tickets |

An order's own `model_gateway`, when Sim Hours sends one, overrides all of these. Neither Friday order had one.

**The builder uses the operator's own Claude Code login.** `claude_code` runs the locally installed Claude Code
CLI under the operator's subscription, not an API key. Its cost in the ledger is the CLI's reported
`total_cost_usd`, marked `subscription_notional`: the list-price equivalent, not cash spent. DashScope calls
are priced from [config/prices.yaml](config/prices.yaml) (`price_table`); OpenRouter calls carry the cost
OpenRouter reports (`gateway_reported`).

## Repositories

- Harness (this repo): https://github.com/Lilly-jhr/vdh-harness
- Friday product repos (made by the harness through a GitHub App, org `my-vdh-factory`):
  `larkspur-pantry-lwh2bk` (lost to the Sim Hours outage, scaffold only), `larkspur-pantry-xbkmyl`
  (first graded run), `larkspur-pantry-oyvkdw` (second run).
- Checks repo (examiner's checks and gate records, written by a second GitHub App): `GH_CHECKS_REPO`.
- Halden Trail (interim) was built from a template in this repo, without a product repo; see CLAIMS.md.

## Evidence

| folder / file | what it holds |
|---|---|
| `ledger/` | hash-chained JSONL: every stage run, model call, gate record and mutation run |
| `conversations/` | the interview behind each mold (`<product>/<order>.jsonl` + `.md`) |
| `deliveries/` | each delivery of each submitted Sim Hours run: request id, version, status, time |
| `RELEASES.md` | each release: version, commit, time, Sim Hours run, gate; then each release commit's stage run, issue, route and harness run |
| `RESULTS.md` | cost and time per stage, per order and per delivery; spend split by cost basis (reported cash vs estimate vs notional vs unknown); routing changes |
| `CLAIMS.md` | claims with their files, known gaps, a note to a client |
| `molds/<product>/<version>/` | the mold (`mold.json`, `MOLD.md`) of every released Friday version; a change adds a dated rule set |
| `evidence/orders/<order>/` | each Friday order's progress events, change plan, mold and the mold stage's inputs (order, request, view, tools, policy pages, samples, conversation) |
| `evidence/products/<product>/` | the live app's per-ticket traces, its `state.db` answers, its model calls, and every gate result with per-check trials |
| `evidence/products/<product>/github.json` | the product repo's commits (author, `Issue` / `Stage-Run` / `Harness-Run` trailers) and issues, exported from GitHub by `scripts/export_repo_provenance.py`: who made each repo, issue and commit |
| `evidence/harness_db/` | the harness database's orders, products, versions and routes (RELEASES.md rows marked "harness.db") |
| `scripts/collect_evidence.py` | copies the above from the harness's work directory; `scripts/operator/` holds the two scripts the operator ran by hand |

The Sim Hours replay exports (`docs/run-*.atif.json` / `.otel.json`) are kept out of git by choice; each one can be
downloaded from its run's debrief. The checks live in a separate repo, `Lilly-jhr/vdh-checks` (DESIGN.md).

## Credits

Third-party code we use as libraries, unmodified (see `pyproject.toml`): the MCP Python SDK (`mcp`),
Starlette, Uvicorn, HTTPX, Pydantic and pydantic-settings, PyYAML, jsonschema, python-ulid, PyJWT,
cryptography, standardwebhooks, the Anthropic and OpenAI Python SDKs, Hypothesis, python-dateutil; pytest and
Ruff for development. External tools: Claude Code CLI, bubblewrap, git, GitHub Apps. The Factory contract and
the Sim Hours world are Sim Hours'.

Ours: everything under `harness/`, `templates/`, `tests/`, `scripts/`, `config/` and `schemas/`. It was
written by the operator with an AI coding assistant (Claude Code); no code was copied from other projects.
The product apps' `app/domain/` code is written by the harness's builder; their `app/kernel/` is copied from
`templates/kernel_app/` and hash-locked. One exception, disclosed in CLAIMS.md: release 1.1.1 of
`larkspur-pantry-xbkmyl` was patched by hand.
