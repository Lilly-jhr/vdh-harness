# Mold: Larkspur Pantry Box Desk (larkspur-pantry-lwh2bk) v1.0.0

Client: Larkspur Pantry

## Rule set rules-v1 (effective from the start)

### S1 Hand every ticket to a person until policy is known  _(default)_
Every customer ticket (skip, pause, cancel, address change, meal swap, missing or spoiled item complaint) is handed to a person: the app sets the ticket to the hand-to-person status with an internal note naming the request type, sends the customer a short acknowledgement that a team member will follow up, and calls no mutating or money-moving tool. This holds until written policy, the team interview and the tool catalogue are available.
> request request.txt: "Customers write to us to skip, pause, cancel, change addresses, swap meals and complain about missing or spoiled items."
> request request.txt: "keeps the kitchen and accounts right"
**Default:** The brief, written policy, tool catalogue, practice samples and team conversation were all empty for this order, so no eligibility, amount, timing or approval rule can be grounded; the safe choice is to hand to a person and move no money. Confirm with the client: What are your written rules (cutoffs, credit/refund amounts, approval limits) for skip, pause, cancel, address change, meal swap and missing/spoiled item tickets, and which systems/tools should the desk use?

## Defaults (decided by the factory; to confirm with the client)

- **D1** (Ticket handling with no policy): Hand every ticket to a person; move no money; change no subscription records.. Why: No written policy, conversation, or tool catalogue was provided.
- **D2** (Hand-to-person status): needs_human. Why: No status name given in any source.
- **D3** (Reply style): Neutral acknowledgement, no commitments, no signature.. Why: No reply style or signature provided.
- **D4** (Money guards): No money tools; zero money actions per entity; test mode only.. Why: No tools or approval limits known.

## Open questions
- Brief / view (people, delivery kinds): inputs/view.json contains null.
- Tool catalogue: inputs/tools.json contains null; no services can be listed.
- Written policy (R-rules): inputs/policy_pages.json contains null.
- Team interview: inputs/conversation.jsonl is empty; no P-rules or personas can be derived.
- Practice samples: inputs/samples.jsonl is empty; no sample responses or money units can be confirmed.

## Changelog

- 1.0.0 (larkspur-order-1, effective now): Skeleton mold: inputs (view, tools, policy, conversation, samples) were empty; all tickets hand to a person.
