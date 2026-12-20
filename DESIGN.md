# Design

One process, `vdh serve`, is the factory and the front door. Products are separate processes it starts and
routes to. Everything it decides goes into a hash-chained ledger (`ledger/*.jsonl`).

## Front door

- **Transport.** Relay: the harness polls Sim Hours' relay for deliveries and posts the replies, so no
  public URL is needed (`harness/frontdoor/relay.py`). The same handlers also serve HTTPS with signed
  webhooks (`standardwebhooks`, `auth.py`).
- **Factory calls** (`submit_order`, order status, release records) go to the factory dispatcher
  (`dispatch.py`). An order is acknowledged within seconds and built in the background.
- **App deliveries** (tickets, approval decisions, scheduled jobs) go to `deliver.py`. It looks up the live
  version for the product (`harness/deploy/router.py`) and forwards the request.
- **Exactly-once.** The app's kernel keys every delivery on its `request_id` in the product's `state.db`.
  A repeat returns the first answer. A request already in progress gets `deferred`, and is finished later
  by the re-drive. Every world write carries an idempotency key built from the request id and the step id,
  so a retried step cannot move money twice.

## Discovery and the mold

1. **Analyse** reads the world's `view` (brief, people, delivery kinds), `tools` and `policy`.
2. **Probes** call the practice copy of the services read-only, to see real response shapes.
3. **Interview** (`harness/discovery/`). A model (qwen3.6-plus) writes role-specific questions from the
   brief and asks each person through `ask_person`, up to 56 questions. A model writes follow-ups on what
   each answer left open (up to 4 per person). Every question and answer is logged to
   `conversations/<product>/<order>.jsonl`.
   - **Non-answers, repeats and canned lines.** A reply that says "I don't know" (and states no fact) or
     repeats what that person said before is handled like this: on a general question it is a strike (two in
     a row drop that person's general questions); on a rule or gap question an "I don't know" is a strike
     (three in a row end that person's interview), while a repeat counts toward a limit of 6 repeats. In both
     cases the question moves to the colleague whose area fits best. Sim Hours' canned "At 09:00: …" lines are
     not recognised as non-answers: the first one counts as an answer, and only repeats are caught (CLAIMS.md).
4. **Mold** (`harness/stages/mold_stage.py`, Claude Code on opus). It writes `mold.json` against
   `schemas/mold.schema.json`. Every rule, service and decision carries `source` entries with a verbatim
   quote and the turn it came from, and the harness rejects quotes that are not in the record. Where nobody
   answered, the item carries a `default` with its reason, alternatives and the question that would confirm
   it, and the product repo's `mold/MOLD.md` marks it. Numbers become typed `params` (cents, days, times) in `app/domain/params.json`.
   - **Client memory.** For a client with an earlier live product, the earlier interview is a second, cited
     input to the mold, and the earlier product's domain code seeds the build. The seed is the earlier
     product's new-order release commit, or the newest older commit whose own tests all pass
     (`green_seed` in `harness/orders/service.py`).
   - **Re-asks.** Every earlier question whose answer stated a rule is asked again, verbatim, to the same
     person, before the new questions (`ask_again` in `harness/discovery/interview.py`).
   - **Debrief feedback.** `scripts/debrief_feedback.py` turns a graded run's replay into
     `feedback/<client>/<run>.md`: the ticket, the order, what the app did, and the operator's reading of what
     was expected. New builds for that client get it as `FEEDBACK.md`, and the builder writes tests from it.
     These are the grader's verdicts on cases that recur across runs; see CLAIMS.md.

## Stages and routing

`analyse → probe → discover → mold → scaffold → implement ∥ examine → gate (up to 3 loops) → deploy`.
Each stage is a `stage_runs` row with its time, cost and commit. Each model call is a `model_calls` row.
Routing is in `config/routing.yaml` for the build stages. The interview, change-classify and reader routes are picked in code from the harness's endpoint settings (`_llm_env` in `harness/frontdoor/server.py`), not from that file; the table below is what ran. The reasons, with measured effects, are in RESULTS.md.

| stage | routed to | why |
|---|---|---|
| mold, implement | Claude Code CLI, opus, jailed | the hardest reasoning. Sonnet left rule logic wrong in rehearsals r1–r3, so the route moved to opus |
| examine | DashScope qwen3.6-plus | cheap. The examiner must be a different model family from the builder, so a shared blind spot is less likely |
| interview | qwen3.6-plus | cheap. Called through DashScope in run 1. From run 2 its calls used the same endpoint settings as the reader, so they went to OpenRouter |
| change classifier | run 1: DashScope qwen3.8-flash; runs 3–4: OpenRouter gpt-4o-mini (run 2's change never arrived) | maps a change order onto existing params in seconds. It shares the reader's endpoint settings, so the reader switch moved it too |
| app reader (live) | OpenRouter gpt-4o-mini | per-call cost is reported, so cost per delivery is measured. Moved from qwen3.8-flash during the Friday runs |
| scaffold, gate, deploy | no model | deterministic |

- **Build mode `kernel`.** The scaffold copies a fixed kernel from `templates/kernel_app/`: front-door
  handler, idempotent step engine, approvals, jobs, world client and reader. It is hash-locked
  (`kernel.lock`). After every builder run the harness restores any kernel file the builder touched, and
  restores `params.json` and `mold/` byte for byte, so a builder cannot move a limit or a fee
  (`_guard_builder` in `harness/stages/pipeline.py`). The builder writes only `app/domain/` (handlers,
  reading, timing) and tests.

## Checks and how the builder is kept from them

- **Where the checks live.** The examiner works in `$SIMHOURS_WORKDIR/examiner/<product>/`, outside the
  product workspace. Its checks are pushed by a second GitHub App (the examiner App,
  `vdh-examiner-lilly[bot]`) to a separate repo, **`Lilly-jhr/vdh-checks`**: `checks/<product>/checks/*.json`
  (one file per check; its `covers` field lists the rule ids it tests, and `origin` says whether a model or the
  harness wrote it) and `checks/<product>/rules.json` (the rules those ids name). The repo was private
  during the builds and has been public since 2026-12-20T01:48Z. The builder process holds no GitHub
  credentials: the harness makes the product commits itself.
- **Gate records.** Each gate writes a summary row to `ledger/gate_records.jsonl` (verdict, checks passed,
  mutation score, commit) and a full record with every check's trials, failures and the tool calls it observed.
  The full records of the Friday products are copied to `evidence/products/<product>/gates/`.
- **Examiner configuration.** The model is set by `examiner_model()` in `harness/stages/services.py`
  (DashScope `qwen3.6-plus`, or the `VDH_EXAMINE_*` settings). The gate's settings are `GateConfig` in
  `harness/examiner/gate.py`: money checks run k = 3 times, at most 40 mutants, minimum mutation score 0.80
  (advisory), and model-written checks advisory (`model_checks_advisory = True`).
- **The builder jail.** The builder runs in `bwrap` with `--unshare-all --clearenv`. The only writable
  bind is the product workspace. `/usr` and `/etc` are read-only, `/tmp` is a fresh tmpfs, and the
  examiner directory, the checks repo and `.env` are not mounted.
  - `assert_separate` in `harness/examiner/examiner.py` refuses to run if the two directories nest.
  - `vdh doctor isolation` records a check that the builder cannot read the checks (`runs/isolation/`).
- **What the examiner sees.** The mold and the conversation, never the code. It writes one or more
  checks per rule: a delivery, a fake world state and the expected tool calls.
- **What the harness adds** (`examiner.py`, `cross_cutting_checks`):
  - repeats and concurrent duplicates of every money check, run k times;
  - prompt injection in customer text;
  - boundary checks around every param.
- **The gate** (`harness/examiner/gate.py`). It runs the checks against the built app with a world
  double. It also runs static checks on `app/domain/`: no clock reads, and only allow-listed imports,
  so no network or subprocess.
- **Mutation testing.** The gate plants bugs in the builder's code (`app/domain/*.py`) and records which ones
  the checks catch (`ledger/mutation_runs.jsonl`; full reports in `evidence/products/<product>/mutation/`).
  - Operators: arithmetic (`+`→`-`), comparisons (`>`→`>=`, `in`→`not in`), `and`↔`or`, constants nudged by
    one, return values swapped, and guard bodies replaced by `pass`.
  - At most 40 mutants per gate (`max_mutants`), sampled from all candidates. Each mutant is tagged with the
    rules of the code it touches, and the report names the checks that killed it.
  - Run 4's release gate (`gate_01MA8ER0WRFF1YNZF77Y9FBEFW`) sampled 40 of 1,101 candidates and killed 7
    (score 0.175, minimum 0.80, advisory). Survivors included a weakened injection test (`or`→`and`), a money
    default changed from 0 to -1, and a looser meal-price match.
- **Rules with no passing check.** The gate lists every rule that no passing check covers
  (`uncovered_rules`). With model-written checks advisory, that list is advisory too: the release goes out
  as `release_degraded`, and the rule ids go back to the builder as feedback. In run 4's release gate the
  uncovered rules were P8 (€300 approval), R2 (cutoffs), P5 (skip), P9 (address) and P11 (missing items).
- **What blocks a release.** A failing money, repeat, injection or boundary check written by the harness
  blocks it. Checks written by the model advise and feed back to the builder, but do not block; in
  rehearsal they were often wrong, as CLAIMS.md says. A harness-written check is built on top of one
  model-written scenario; if that scenario fails too, the harness check is set aside. In run 4 that set
  aside every harness money check (CLAIMS.md, Known gaps).
- **Verdicts.** `release`, `release_degraded` (blocking checks pass but advisory ones fail on the last
  loop) or `reject`.

## Deployment and the traffic channel

- `deploy` copies the release to `products/<pid>/releases/<version>/` and starts it on a fresh port
  (`supervisor.py`). It waits for health, then switches the route atomically (`router.switch`, persisted
  in `harness.db`).
- The old version keeps serving its in-flight requests until it is idle, then retires. Nothing is
  refused during a switch.
- **A delivery that arrives during a change-over** (`ChangeHold` in `harness/orders/service.py`,
  `_process` in `harness/frontdoor/deliver.py`):
  - When a change order arrives, the product goes on hold. A delivery that the new rules could decide
    differently, and whose virtual time is at or after the change, is not sent to the app. It is answered at
    once with `deferred` ("accepted during change-over; completes on new policy") and queued for re-drive.
    Approval decisions, refund settlements and scheduled jobs are never held: they act on decisions already
    stored, which both versions share.
  - The hold ends when the new rule set's version is live (the parameter fast path). The re-drive then takes
    a fresh route snapshot, so the held delivery runs on the new version.
  - **Bound on the delay:** a hold lasts at most `HOLD_MAX_S` = 600 s. After that it is released to whatever
    version is live, with a warning in the log. The customer's ticket is answered at most about 10 minutes
    late, plus processing time.
  - **Measured:** in the three Friday changes (runs 1, 3 and 4) the hold lasted 4 s, from the change order to
    the new version being live (`change` stage rows in `ledger/stage_runs.jsonl`). No delivery arrived in those
    windows, so none was held (`deliveries/`).
  - The hold does not cover the code build of a change that needs code. Tickets during that build are served
    by the parameter version. That is how LK-23 in run 4 got the old remedy (CLAIMS.md).
- Each delivery is recorded with the version that served it (`deliveries/`).
- Releases are commits in the product repo, each with its issue. The `deploy` stage row carries the
  commit sha, and `RELEASES.md` lists them.

## How a change goes live

1. A change order arrives through `submit_order` with the product id.
2. **Classify.** The reader model maps the request onto the mold: which params change, from when, and
   whether new behaviour needs code (`needs_code`).
3. **Fast path** (params only). The harness writes a new rule set with `effective_from` into the mold and
   `params.json`, commits it with its issue, starts the new version beside the old one and switches. The
   kernel applies the rule set in force at each ticket's time, so tickets from before the change keep
   the old rules.
4. **Full path** (`needs_code`). The builder (`implement.change`) edits the domain code. Then:
   - **Quick gate** (`gate.change.quick`): no examiner model and no mutation, run on a copy of the checks
     taken before the change. If nothing unsafe fails, the new code goes live at once and the change is
     reported (the early switch).
   - The full examine and gate loop then runs in the background. If it changes the code, the result ships
     as a patch version (e.g. 1.2.1) with no second report.
   - If the quick gate fails, the old order applies: full gate, then switch, then report.

   Run 3 used the old order and went live after the run had ended. Run 4 went live 4 minutes after the
   change arrived.
5. In both paths, the harness reports `report_change_live` to Sim Hours.

## Known limit of the checks, and the next step

The practice copy of a client's services can be empty (Larkspur's was: every probe returned `*_unknown` or an
empty list). The examiner then writes its fake records and channel names from the mold alone, so a build can
pass every check and still fail against the real world. The first two Friday runs failed that way. The next steps, in
order:

1. The kernel records the first real response of each read tool in a live run (ids and text stripped). That
   becomes client memory, so the next build's examiner gets real `sample_response`s.
2. Before the gate, every fixture is checked against those samples: same keys, nesting and units. A
   fixture that does not match is rewritten, not run.
3. Every channel, limit and cutoff the app uses must come from a cited source. A check fails any name
   that has none, such as a default channel.
4. Grounded money checks block a release, not only the harness-derived ones.
5. Failed graded cases from a debrief become fixed regression checks with their real records.
   Done in part for runs 3–4: they reach the builder as `FEEDBACK.md`, but they are not gate checks yet.
