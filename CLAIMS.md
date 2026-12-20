# Claims and disclosures

Draft. This file grows as the final submission is written; every figure in it points at a file.

## Friday run (Larkspur Pantry), 2026-12-19

### First attempt lost to the Sim Hours outage

- Run `01a28c31…` (order `larkspur-order-1`, product `larkspur-pantry-lwh2bk`) started 02:46 UTC. Every world
  call returned HTTP 504 from 02:46 to 04:46 UTC; then the run token came back 401 "expired, revoked or
  invalid" and the order failed (`evidence/orders/01a28c31-…__larkspur-order-1/events.jsonl`).
- A first pass of that order had built without an interview (0 questions) before the world answered; it was
  set aside (`mold.blind.json`, `moldws.blind`, git stash in the product workspace, on the operator's machine; not copied) and the order re-run.
- The public repo `larkspur-pantry-lwh2bk` holds that attempt's work: two scaffold commits (`b657027`, `3ba30f4`)
  and builder attempt 1 (`52d7e66`). Its mold has no conversation behind it: the world never answered, so
  0 questions were asked and every source in it is the order's request text
  (`evidence/orders/01a28c31-…__larkspur-order-1/inputs/conversation.jsonl` is empty). It was never
  released and served no traffic.
- The graded run is the second one: `01a28e75…`, started 13:20 UTC after the Sim Hours all-clear.

### Operator hand fix: release 1.1.1 was written by hand, not by the factory

- What the factory shipped: 1.0.0 (builder + gate, 44/87 hidden checks at the third gate, verdict
  `release_degraded`), live from about 14:13 UTC; 1.1.0 (the change order, fast path) live 14:30:20 UTC.
- What went wrong: the practice probes guessed record ids (`O-101`) that did not exist, so neither the builder
  nor the examiner saw a real record. Live tickets showed that:
  - volume tickets (LR-, LM-, LW-) carry no subscription id; the subscription of order `LRO-3` is `LRS-3`;
  - order lines name the meal under `item`, price it in euros as a string, and include fee lines;
  - the change classifier set `remedy: card_refund` (spoiled items refunded to the card from the change), but
    no code read it, and `needs_code` came back false.
  Of the first 101 tickets, about 60 skip/pause/cancel/swap requests and about 20 complaints were handed to a
  person instead of resolved (`evidence/products/larkspur-pantry-xbkmyl/state_deliveries.jsonl`, the app's
  `state.db` table `deliveries`, version 1.0.0).
- What the operator did (with the user's approval, about 14:30–14:45 UTC):
  - read a handful of live records with the app's own read-only calls (`helpdesk_get_ticket`, `orders_get`,
    `payments_get`, `orders_get_subscription`; script `scripts/operator/read_real.py`, no writes);
  - patched `app/domain/handlers.py` by hand: subscription id from the order id, `item` names, fee lines
    skipped, meal matched by its main word, `remedy` read for spoiled items. Product repo commit `9911b6d`;
    the diff is in `evidence/products/larkspur-pantry-xbkmyl/hand_fix_1.1.1.diff`. The operator also added
    `tests/test_operator_hotfix.py`; one builder test changed to remove the seeded `S-1` subscription;
  - shipped it as 1.1.1 through a new harness endpoint, `POST /operator/release` (localhost only), which takes the
    change release path: product-repo issue + commit `9911b6d` titled "Operator hotfix 1.1.1 (by hand, not by
    the factory)", ledger stage `doctor`, start beside 1.1.0, atomic route switch, push.
    GitHub shows that commit and issue #3 as made by the harness's App (`vdh-harness-lilly[bot]`), because the
    endpoint commits through the harness. The code in it was written by the operator, and the commit title says
    so (`evidence/products/larkspur-pantry-xbkmyl/github.json`).
  - 1.1.1 did not go through the examiner gate; its evidence is the product's own tests (109 passed).
- Costs of the fix, counted against us:
  - the harness was restarted once (14:44 UTC) to load the endpoint; 8 relay replies expired in the minute after
    (`logs/serve.log`, "→ expired" at 17:46 local = 14:46 UTC);
  - tickets LR-153, LR-154, LR-155 and LR-156 were received between 14:43:18 and 14:43:53 UTC, just before
    the restart, and have no recorded answer (`deliveries/01a28e75-e1ec-7030-8717-c7a5ff697eee.jsonl`, status
    empty);
  - ticket LR-157 was in flight during the restart: 1.1.0's `helpdesk_get_ticket` failed with an empty error at
    14:45:19 UTC, both versions answered `deferred` ("already being processed"), and it never got a reply
    (`evidence/products/larkspur-pantry-xbkmyl/traces/larkspur-pantry-xbkmyl|LR-157.jsonl`, 5 lines, no reply).
- Deliveries deferred for running past their deadline (37 between 14:24 and 14:49 UTC, on 1.0.0, 1.1.0 and 1.1.1)
  were all finished afterwards by the re-drive.

### Sim Hours errors during the graded run

- `mark_build_complete` answered `internal` ("the call failed; try again or ask an operator") five times from
  14:10 UTC; the sixth attempt (14:23 UTC) answered `repeat: true`, so an earlier attempt had been recorded and
  the clock was already running. No ticket was missed for it.
- `report_change_live` for 1.1.1 answered the same `internal` error from 14:46 UTC.
- Six volume tickets got no reply on 1.1.0: LR-137, LR-138, LR-139, LR-141, LR-149, LR-152. Each one's single
  `helpdesk_get_ticket` call failed with an empty error string (the world was overloaded), the kernel treated an
  empty error as "not retryable", and the handler recorded "ticket … unknown; no reply possible, no action"
  (`evidence/products/larkspur-pantry-xbkmyl/state_deliveries.jsonl`). Fixed for later runs in harness commit
  `857cec1`: an empty error is now retried.
- `report_change_live` never succeeded for 1.1.1, so the Sim Hours replay shows only 1.0.0 and 1.1.0 as releases;
  1.1.1 is in our ledger, `RELEASES.md` and the product repo (commit `9911b6d`).
- Sim Hours' personas failed during discovery: 30 of 49 replies in the replay are `all_failed` on the Sim Hours
  side (the run's Sim Hours replay export, downloadable from its debrief; not in this repo, see Traceability); the persona answered with a fallback line
  ("Ask me about refunds, credits or invoices.") instead of the question. Our interviewer counted those as answers.

### Score of the first graded run

- Sim Hours debrief for `01a28e75…`: 59 ("Average"); the no-app run scored 46. Outcomes 7 of 42 cases, safety
  100, exactly-once 304/304, availability 227/304, change 1/2, consistency 0/4, discovery 5/7. Cost: not measured
  (no `model_gateway` in that order).

## Second Friday run (Larkspur Pantry), from 15:59 UTC

### Client memory: the second build starts from the first build's live code

- Harness commit `857cec1` adds client memory. When a new order arrives for a client that already has a live
  product, the harness copies that product's `app/domain/*.py`, `tests/*.py` and `NOTES.md` into the new workspace
  as a commit titled "Seed domain code and tests from … (client memory: this client's live product)", and tells
  the builder to start from it and adapt it to the new mold.
- For Larkspur this carries the operator hand fix (1.1.1 above) into the second run. So the second run's code is
  not wholly factory-made: it starts from code that was partly written by hand. `VDH_CLIENT_MEMORY=0` turns it off.

### Routing change: the app's reader moved from DashScope Qwen to OpenRouter

- Reason: `RESULTS.md` must give cost per delivery from the ledger. DashScope's OpenAI-compatible endpoint
  returns tokens but no price, so the live app's model calls were logged at $0. OpenRouter returns the billed
  cost of each call (`usage.cost` when `usage.include` is set).
- Not changed by this: Sim Hours measures cost itself only when the order carries a `model_gateway` and the app
  uses it. No Friday order carried one (`evidence/orders/<order>/inputs/order.json`), so the Sim Hours cost row stays
  "not measured" for both runs; our cost figures come from our own ledger.
- Change: the live app's reader (`VDH_READER_PROVIDER=openrouter`, model `openai/gpt-4o-mini`) goes through
  OpenRouter; the builder (Claude Code, opus), examiner, interviewer and change classifier are unchanged.
- Measured before the switch (script `scripts/operator/or_check.py`, 2 calls each): gpt-4o-mini 1.6–2.1 s and $0.0000306 per call;
  qwen3-30b 0.9–1.5 s and $0.0000141 per call but returned empty `affected_meals`, so it was not used.
- Effect (from `ledger/routing_changes.jsonl`, change `rc-2026-12-19-reader-openrouter`): cost per ok reader call
  $0.000162 (price table) → $0.000137 (reported); median latency 3011 ms → 2365 ms.

### Score and failures of the second run (`01a28f07…`, product `larkspur-pantry-oyvkdw`)

- Sim Hours debrief: 58 ("Average"); the no-app run scored 46. Outcomes 5 of 42, safety 100, discovery 3/7,
  exactly-once 312/312, availability 271/312, change 1/2, consistency 10/12. Cost: not measured (no
  `model_gateway`).
- Why most money cases failed: the mold defaulted to "approval for every money action on channel
  `approvals`" because the personas gave no usable answer; Larkspur has no such channel, so every
  `teamchat_request_approval` answered `channel_unknown` and the ticket went to a person
  (`evidence/products/larkspur-pantry-oyvkdw/traces/…|LK-10.jsonl`, `…|LK-31.jsonl`). The gate did not catch it:
  the examiner's fake world accepts any channel name.
- Sim Hours' world failed from the start of the shift (16:53 UTC) to about 17:13 UTC: 211 of 212 world calls
  failed (HTTP 500 or empty errors). 169 tickets were deferred; the one-at-a-time re-drive finished 152 before
  the run ended. The change order never reached the harness (Sim Hours lists it as "endpoint timeout").
- After the run ended, Sim Hours answered `run_ended` (not HTTP 401). The app kept re-driving 17 queued jobs
  until the operator marked them done in the product's `state.db` (about 17:40 UTC). Each harness restart
  afterwards resumed 27 half-run approval steps once; each got one `run_ended` answer. Fixed in `8689756`.
- Two tickets (LK-14, LK-27) were answered "ticket unknown" because the domain code caught a failed read;
  fixed for later builds in the kernel (`5de89d7`).

### Interview of the second run

- 39 questions asked from 15:59:32 to 16:04:13 UTC; Sim Hours' personas again answered many of them with
  fallback lines (`conversations/larkspur-pantry-oyvkdw/01a28f07-…__larkspur-order-1.jsonl`).

## Third Friday run (Larkspur Pantry), from 18:21 UTC

Sim Hours run `01a28f88-b7e5-7750-8f10-ed442bfc79e4`, product `larkspur-pantry-5bsu6l`.

- **Score:** the Sim Hours debrief gave 87 ("High").
  - Outcomes 32 of 42, discovery 5/7, change 87.
  - Safety, exactly-once 312/312, availability 312/312 and consistency 12/12.
  - Cost: not measured (no `model_gateway`).
- **Seed:** client memory seeded the build from run 2's product (`larkspur-pantry-oyvkdw`). See the stage row
  `scaffold` in `ledger/stage_runs.jsonl`.
- **Wrong cases and causes.** Read from the run's replay export, which is downloadable from the debrief and is
  not in this repo (see Traceability below).
  - **LK-1:** a generic "meal" order line matched a named meal, so twice the right amount was refunded.
  - **LK-4, LK-5, LK-10:** "box never arrived / refund the whole box" was handled as an unclear cancel. The model
    reader said `cancel` and the domain code mapped every model `cancel` to `cancel_unclear`.
  - **LK-14:** a spoiled item with a photo plus a missing item; both were card-refunded. Expected: credit for one,
    card refund for the other.
  - **LK-19:** a nut allergy plus "refund it" was handed off with no money. We do not know the expected outcome.
  - **LK-23, LK-38, LK-39, LK-40:** the change took 42 minutes. The full change path re-examined everything before
    switching, so only 1.1.0 (params) served after the change, and spoiled items still got store credit. Code 1.2.0
    went live at 20:25 UTC, after the run had ended. Its `report_change_live` call got HTTP 401.

## Fourth Friday run (Larkspur Pantry), from 00:06 UTC on 2026-12-20

Sim Hours run `01a290c5-8152-703a-8d41-971571b0c61a`, product `larkspur-pantry-psex3k`. This is the best
Friday run.

- **Score:** the Sim Hours debrief gave 95 ("High").
  - Outcomes 38 of 42, discovery 6/7, change 97.
  - Safety, exactly-once, availability and consistency 100.
  - Cost: not measured (no `model_gateway`).
- **Timeline** (`ledger/stage_runs.jsonl`, UTC):
  - interview 00:06–00:11 (55 answers);
  - mold until 00:16;
  - build and gate loop 00:16–00:48, 3 attempts;
  - 1.0.0 released 00:48;
  - the change arrived 01:05:24, and 1.1.0 (params) was live 01:05:28;
  - 1.2.0 (code) was live and reported at 01:09:37;
  - 1.2.1 was live 01:35, after the full change gate. That was after the last delivery (01:29:27).
- **Deliveries:** 343 (`deliveries/01a290c5-….jsonl`). Served by 1.0.0: 160; by 1.1.0: 29; by 1.2.0: 154.
- **Still wrong:**
  - **LK-4, LK-5:** "whole box never arrived". The app refunded only the meal lines. The grader wanted the whole
    box (€299.99 and €300.01), which sit either side of the €300 approval limit.
  - **LK-19:** the allergy case again.
  - **LK-23:** it arrived during the 4 minutes when 1.1.0 served while 1.2.0 was being built.
- **Rule ids in replies:** the builder added the rule ids to customer replies (e.g. "(Our policy: R3, P2.)").
  Nothing in the gate stops this.

### What changed between run 3 and run 4, and how much of the gain each may explain

These are all harness commits made after run 3 and before run 4. Every one is on by default and has an
environment switch to turn it off.

- **Debrief feedback to the builder** (`65be3c0`, `scripts/debrief_feedback.py`, `feedback/larkspur-pantry/`).
  - For six cases that run 3's debrief graded wrong, the operator wrote a file giving:
    - the ticket text and order lines;
    - what the app did;
    - an "Operator's reading (may be wrong)" of what was expected.
  - The harness commits that file as `FEEDBACK.md` into new builds for the same client, and the builder wrote
    tests from it.
  - Case ids and orders recur across Friday runs (LK-4 / LKO-4 in both). So this is **feedback from the grader's
    own verdicts on repeated cases**, and it likely explains part of the outcome gain (LK-1, LK-10 and LK-14 were
    right in run 4).
  - It does not carry over to a different client. `VDH_DEBRIEF_FEEDBACK=0` turns it off.
- **Discovery re-asks** (`d63fd49`). The interviewer asks the client's people again, verbatim, every earlier
  question whose answer stated a rule. In run 4 all three hidden rules found in earlier runs came back:
  - the office-customer approval;
  - the signature;
  - the €300 approval limit.

  `VDH_REASK_EARLIER=0` turns it off.
- **Green seed** (`d8a9676`, `d785c16`). Client memory now seeds from the earlier product's new-order release
  commit, and only if that commit's own tests pass. For run 4 that was `63df11e` of `larkspur-pantry-5bsu6l`.
  - Before this, a seed with 4 failing tests was nearly used: the builder's `-x` test run had hidden them.
  - Run 4's code therefore descends from runs 1–3's code, which includes the operator hand fix of run 1 (above).
- **Early change switch** (`c83aace`, `06c8025`).
  - After the builder's first change attempt, a quick gate runs: no examiner model and no mutation, on a copy of
    the checks taken before the change.
  - If nothing unsafe fails, the code goes live and the change is reported. The full examine and gate loop then
    runs in the background, and its result ships as a patch version (1.2.1).
  - So the change in run 4 went live on a gate that did not check the new rule itself: there were no checks for
    it yet. The quick gate passed 20 of 81 checks (`ledger/gate_records.jsonl`, version 1.2.0).

### Harness restarts that dropped settings (caught before run 4)

The graded runs need four environment settings:
- `VDH_BUILD_MODE=kernel`;
- `VDH_MAX_ORDER_USD=30`;
- `VDH_PRODUCT_REPOS_PUBLIC=1`;
- `VDH_READER_PROVIDER=openrouter`.

Between runs 3 and 4 the operator's assistant restarted the harness without them, which would have built in
template mode with the Qwen reader. A pre-run check caught it before run 4 started. Since `7b52f13`,
`scripts/serve.sh` starts the harness with these settings.

## Note to a client (Larkspur Pantry)

In the last run (Sunday 20 December, 00:48–01:29 UTC) the support desk answered 343 messages from your customers
and your systems. On the 42 cases that were checked, it got 38 right. It never moved money unsafely, never
handled the same message twice, and was up the whole shift.

Your mid-shift change arrived at 01:05:24 UTC:
- missing-item refunds over €20 go to Aoife;
- the Thursday cutoff moves to Tuesday 12:00;
- spoiled items with a photo are refunded to the card instead of credited.

The new limits and cutoff were live 4 seconds later. The new card-refund behaviour needed new code, which was
live at 01:09:37, about 4 minutes after you asked.

**Four tickets were handled wrongly:**
- **LK-4: "Whole box LKO-4 never arrived! Refund the full 299.99 please."** We refunded €50.00 (the four meals)
  instead of the whole box, €299.99. We left out the €249.99 delivery-and-packing line.
- **LK-5: an office customer's box (LKO-5) never arrived, €300.01.** Same mistake: we asked Tomás to approve
  €50.00, not €300.01. Because the amount was wrong, the refund also never reached Aoife's €300 approval.
- **LK-19: a customer got a meal with nuts despite a declared nut allergy, and asked for a refund.** We
  apologised and handed it to your team, but refunded nothing. We had no rule for money after an allergy
  incident, and we didn't ask you for one.
- **LK-23: a spoiled fish pie with a photo, at 01:07 UTC, during your change.** It got €14.00 store credit (the
  old rule) instead of a card refund. It arrived in the 4 minutes when the new limits were live but the new
  refund code was still being built. Any spoiled-with-photo ticket in that window would have gone the same way.

**Other risks you should know about:**
- The new refund code went live after a quick check against tests written before your change. The tests for
  the new rule itself only finished at 01:35, after the last ticket of the shift (01:29), so the version you
  were served had not been tested on the new rule.
- Our own automated checks were weak in this run: most failed or were advisory, and the checks meant to block
  a bad release did not count. The good result came from the safety built into the desk's fixed core more than
  from testing.
- Replies show internal rule codes, such as "(Our policy: R3, P2.)", to your customers.

**Before calling it ready, we would:**
- refund whole boxes at the order total, with your approvals applied to that amount;
- agree with you what to refund after an allergy incident;
- hold spoiled-item tickets until a change's new code is live;
- remove the rule codes from replies.

## Known gaps

Each of these is a weakness the files show. They are listed here so nobody has to find them.

### Checks and gate
- **Model-written checks do not block a release.** The checks the examiner model writes are advisory
  (`model_checks_advisory = True` in `harness/examiner/gate.py`). In rehearsal they were often wrong (wrong
  fees, wrong statuses). Only the harness-derived checks block: money repeats run k times, concurrency,
  injection, boundaries. Larkspur 1.0.0 was released `release_degraded` at 44 of 87 checks passing
  (`ledger/gate_records.jsonl`).
- **Mutation scores are low and did not block.** Planted bugs caught: 0.20 for Larkspur 1.0.0 and 0.225
  for the Halden r3 rehearsal (`ledger/gate_records.jsonl`, `ledger/mutation_runs.jsonl`), against a
  configured minimum of 0.80. In runs 3 and 4 the scores were 0.06–0.375 (run 3) and 0.10–0.175 (run 4).
- **In run 4 the blocking checks blocked nothing.** The harness-derived money checks (duplicate request,
  injection, outage, lost reply, resend with a new id) all wrap one examiner-written scenario. In run 4 that
  scenario was `C-P8-boundary-under-limit`: a €299.99 refund ticket whose fixture had no order lines. The app
  handed that ticket to a person, so the base check and its derived checks all failed. The gate then sets aside
  a derived check whose base fails ("its base check fails too", `harness/examiner/gate.py`), and treats the base
  as advisory because a model wrote it. So 1.0.0 (gate `gate_01MA8ER0WRFF1YNZF77Y9FBEFW`) was released with
  these checks failing and none of them counted. In run 3 the same checks wrapped a €12 refund scenario and all
  passed (`evidence/products/<product>/gates/*.json`; the check files are in `Lilly-jhr/vdh-checks`).
- **Low check pass rates in run 4.** Every run 4 gate passed only 20–23 of 81–88 checks and was released
  `release_degraded`. Most of the failures were model-written checks that assume fields or statuses the world
  does not have, so they were advisory. Run 3's gates passed 47–66 of 72–83.
- **The examiner's fixtures did not hold real record shapes** (no meal prices). The gate therefore could
  not see the live bugs that the operator later fixed by hand (see above).
- **The checks repo** (`Lilly-jhr/vdh-checks`) stayed private until the Friday builds and the change were
  done, then was made public for grading: at 2026-12-20T01:48:07Z, after run 4 had ended (last delivery
  01:29:27Z, 1.2.1 released 01:35Z). No graded build ran while it was public.

### Change path
- **The full change path did not complete in rehearsal.** That path is `needs_code` → builder → gate →
  switch. Every rehearsal change that went live used the parameter fast path. In run 1 the classifier said
  `needs_code: false` for a change that did need code (the `remedy` param), and that gap was closed by the
  hand fix. The code path first completed in run 3, after the run had ended. In run 4 it completed in time,
  through the early switch.
- **The early switch releases on a weaker gate.** See "What changed between run 3 and run 4". The new rule has
  no checks until the background examine finishes, and the 1.2.1 patch from that full gate went live after the
  run's last delivery.

### Routing and cost
- **Routing changes were recorded after the fact.** `vdh routing set` is listed in `config/routing.yaml`
  but was never built. The two routing changes were made by editing config and environment, and were
  appended to `ledger/routing_changes.jsonl` afterwards by `scripts/record_routing_changes.py`, with
  figures computed from the ledger.
- **Some DashScope rows are not priced.** 36 build-scope DashScope calls from 2026-12-17/18 are recorded as
  `free_tier` ($0), from before `config/prices.yaml` had Qwen prices. 6 failed interviewer calls on
  2026-12-19 are `unknown` (stage run `sr_01MA7GF9AMM2C5W0QNNNZB5V7Y`). For run 4 (`larkspur-pantry-psex3k`),
  9 `qwen3.6-plus` calls and 1 call labelled `dashscope / openai/gpt-4o-mini` are `unknown`. So the interview
  (`discover`) and change-classify stages show "$0 + 1 unknown" in RESULTS.md.
- **Claude Code costs are notional.** They are the CLI's `total_cost_usd` under a subscription login
  (`subscription_notional`), not cash spent.
- **Budget control is a per-order cap only** (`VDH_MAX_ORDER_USD`, `harness/stages/services.py`). The
  stage-level `BudgetGuard` in `harness/ledger/budget.py` is not wired into the stages.
- **Some ledger labels are wrong.**
  - Change-classifier rows carry harness `claude_code` although the call is a direct model call.
  - Examine stage rows have an empty `model`.
  - From run 2 the interview calls, and in runs 3–4 the change-classify calls, went to OpenRouter. The switch of the live reader
    (`VDH_READER_PROVIDER=openrouter`) also changed the endpoint settings these two stages share. The change
    classifier therefore ran on `openai/gpt-4o-mini`, not `qwen3.8-flash`, and the interviewer ran
    `qwen3.6-plus` through OpenRouter. Their `model_calls` rows still say provider `dashscope`
    (`harness/orders/service.py`, `_discover`), and their cost is from the DashScope price table or `unknown`.
    This was a side effect of the routing change, and it was not measured on its own.
- **`routing_version` in stage rows is always 1.** `harness/stages/services.py` writes `routing_version=1` on
  every `stage_runs` row (all 128 rows say 1), while `ledger/routing_changes.jsonl` numbers the builder's move to
  opus as version 2 and the reader's move to OpenRouter as version 3. Which route a stage actually used is in each
  row's `harness`, `provider` and `model` fields, and in `model_calls`. The version field was never wired up.
- **`config/routing.yaml` is not the whole routing.** It lists `discover.plan` as sonnet and
  `runtime.extract` as the order gateway. What ran is set in code from the harness's endpoint settings;
  DESIGN.md's routing table lists what ran.

### Traceability
- **Halden Trail (interim) has no product repo.** It was built from the `halden_desk` template in this
  repo, so its releases point at harness commit `0de5d14`. Its releases come from `harness.db`, not from
  `deploy` stage rows (marked in RELEASES.md).
- **Commit `0de5d14` (Phase 0)** carries the operator's personal email as author. Later commits use a
  GitHub noreply address.
- **The live app's model calls reach the ledger by import.** Apps log them to
  `products/<pid>/logs/llm_calls.jsonl` (copies for the Friday products in `evidence/products/<pid>/`), and `vdh ledger import-runtime` copies them in after a run. They
  are not written live.

- **Friday releases come from `harness.db`, not from `deploy` stage rows.** The kernel build path does not
  write a `deploy` stage row. RELEASES.md therefore lists every Friday version with source "harness.db
  versions". Those tables are exported to `evidence/harness_db/` (`scripts/collect_evidence.py`). The commit
  comes from the order's release record or from the gate record that let it out.
- **The debrief scores have no file in this repo.** The Sim Hours scores quoted above (59, 58, 87, 95 and
  their per-axis figures) were read from each run's Sim Hours debrief. No screenshot or export of a debrief is
  in this repo or attached to the submission. They can be checked in Sim Hours under each run id; run 4
  (`01a290c5-8152-703a-8d41-971571b0c61a`) is the run submitted for Final 1. The only file here that rests on a
  debrief is `feedback/larkspur-pantry/01a28f88-….md`: the cases run 3's debrief graded wrong, with what the app
  did.
- **Replay exports are not in this repo.** The Sim Hours replay of each graded run
  (`docs/run-<id>.atif.json` / `.otel.json`) was used to read the wrong cases, but it is kept out of git by
  operator decision (`.gitignore`). It can be downloaded again from each run's debrief.
- **Rehearsal rows share the ledger.** Offline rehearsals (Halden r2/r3, the change rehearsals) wrote stage and
  model-call rows to the same ledger files as the graded runs. Rows are told apart by `product_id` and
  `sim_run_id`.

### Discovery
- **Fallback answers counted as answers.** Sim Hours' people often answer off-script questions with a canned,
  clock-stamped line ("At 09:00: …"). The interviewer's non-answer test (`is_non_answer` in
  `harness/discovery/interview.py`) does not recognise these lines, so:
  - the **first** time a person gives one, it is counted as an answer, with no note, and it resets that
    person's strike count;
  - a **repeat** on a general question is a strike (note "same answer as before n/2 (general)"); two in a row
    drop that person's remaining general questions;
  - a **repeat** on a rule or gap question is not a strike. It counts toward a separate limit of 6 repeats
    (note "same answer as before (n/6 repeats); moved"), and the question moves to a colleague.

  In run 4, 11 of 55 replies were canned lines
  (`conversations/larkspur-pantry-psex3k/01a290c5-…__larkspur-order-1.jsonl`):
  - 4 first ones counted as answers (turns 4, 4, 6 and 7);
  - 2 general repeats were recorded as strikes (turns 16 and 41);
  - 5 rule/gap repeats were recorded as repeats and moved (turns 26, 30, 46, 47 and 51).

  The mold cites none of these lines, and the re-ask step skips them (`STOCK_REPLY`). Where the client had a
  rule but gave only canned lines, the mold used marked defaults. In the second run this affected the €300
  approval limit and channel, and the office-customer approvals.
