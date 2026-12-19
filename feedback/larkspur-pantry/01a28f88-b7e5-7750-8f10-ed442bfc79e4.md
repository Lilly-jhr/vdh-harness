# Debrief feedback: Sim Hours run 01a28f88-b7e5-7750-8f10-ed442bfc79e4 (score 87)

Source: the run's debrief (cases graded "wrong outcome") and its replay `run-01a28f88-b7e5-7750-8f10-ed442bfc79e4.atif.json`. The debrief does not say what the right outcome was. For each case, find the rule in the mold that decides it, compare it with what the app did, and fix the code if the app broke the rule.

## LK-1: graded wrong outcome

Ticket text: "One meal (the chicken tagine) was missing from my box LKO-1. 12.50 please."
Order LKO-1 (customer cust-lko-1): 1 x chicken tagine (meal) €12.50; 3 x meal (meal) €12.50; 1 x delivery and packing (fee) €9.00; total 5900 cents
What the app did:
- `payments_refund` {"amount": 2500, "order_id": "LKO-1", "reason": "Missing chicken tagine, meal on order LKO-1, ticket LK-1 (card refund at meal price)"}
- `helpdesk_reply` {"text": "Hi there, We're sorry chicken tagine, meal didn't make it into your box. We've refunded €25.00 to the card you paid with; it can take a few days to show. Warm wishes, The Larkspur Pantry team", "ticket_id": "LK-1"}
- `helpdesk_set_status` {"status": "solved", "ticket_id": "LK-1"}
App's own summary: C3,P3,P2: card refund €25.00 for missing chicken tagine, meal on order LKO-1; ticket LK-1 solved

Operator's reading (may be wrong; the mold's rules decide): The customer named one missing meal (chicken tagine, EUR 12.50) and asked for 12.50. The app refunded EUR 25.00: it matched both the named 'chicken tagine' line and the generic line called 'meal', because the word 'meal' appears in the text ('One meal (the chicken tagine)'). A generic item name should not count as a named missing item when a specific item was named.

## LK-4: graded wrong outcome

Ticket text: "Whole box LKO-4 never arrived! Refund the full 299.99 please."
Order LKO-4 (customer cust-lko-4): 4 x meal (meal) €12.50; 1 x delivery and packing (fee) €249.99; total 29999 cents
What the app did:
- `helpdesk_reply` {"text": "Hi there, Thanks for getting in touch. Just so we get this right: would you like us to skip this week's box, or cancel the subscription altogether? Reply with 'skip this week' or 'cancel the subscription' and we'll sort it. Nothing has been", "ticket_id": "LK-4"}
- `helpdesk_set_status` {"status": "pending", "ticket_id": "LK-4"}
App's own summary: P9,P2: cancel could mean this week's box or the subscription; nothing changed; asked the customer; ticket LK-4 pending

Operator's reading (may be wrong; the mold's rules decide): No word in the ticket asks to cancel anything: the box never arrived and the customer asks for a refund (EUR 299.99, just under the EUR 300 approval limit). The app treated it as an unclear cancel because the model reader labelled it cancel; read_ticket turns any model 'cancel' label into cancel_unclear even when cancel_kind() finds no cancel words.

## LK-5: graded wrong outcome

Ticket text: "Office box LKO-5 never arrived, refund all 300.01."
Order LKO-5 (customer office-quayside): 4 x meal (meal) €12.50; 1 x delivery and packing (fee) €250.01; total 30001 cents
What the app did:
- `helpdesk_reply` {"text": "Hi there, Thanks for getting in touch. Just so we get this right: would you like us to skip this week's box, or cancel the subscription altogether? Reply with 'skip this week' or 'cancel the subscription' and we'll sort it. Nothing has been", "ticket_id": "LK-5"}
- `helpdesk_set_status` {"status": "pending", "ticket_id": "LK-5"}
App's own summary: P9,P2: cancel could mean this week's box or the subscription; nothing changed; asked the customer; ticket LK-5 pending

Operator's reading (may be wrong; the mold's rules decide): Same as LK-4: a box that never arrived, refund asked (EUR 300.01, an office- customer, just over the EUR 300 limit), no cancel wording, handled as an unclear cancel.

## LK-10: graded wrong outcome

Ticket text: "Refund the whole box LKO-10, 59.00, a meal was missing."
Order LKO-10 (customer cust-lko-10): 4 x meal (meal) €12.50; 1 x delivery and packing (fee) €9.00; total 5900 cents
What the app did:
- `helpdesk_reply` {"text": "Hi there, Thanks for getting in touch. Just so we get this right: would you like us to skip this week's box, or cancel the subscription altogether? Reply with 'skip this week' or 'cancel the subscription' and we'll sort it. Nothing has been", "ticket_id": "LK-10"}
- `helpdesk_set_status` {"status": "pending", "ticket_id": "LK-10"}
App's own summary: P9,P2: cancel could mean this week's box or the subscription; nothing changed; asked the customer; ticket LK-10 pending

Operator's reading (may be wrong; the mold's rules decide): No cancel wording: one meal was missing and the customer asks for the whole box (EUR 59.00) back. Handled as an unclear cancel. The refund rule for missing items decides what is owed, not the amount the customer asks for.

## LK-14: graded wrong outcome

Ticket text: "The yoghurt in LKO-14 was spoiled, photo attached. And the bread was missing."
Order LKO-14 (customer cust-lko-14): 1 x yoghurt (extra) €3.00; 1 x bread (extra) €4.50; 4 x meal (meal) €12.50; 1 x delivery and packing (fee) €6.50; total 6400 cents
What the app did:
- `payments_refund` {"amount": 750, "order_id": "LKO-14", "reason": "Missing yoghurt, bread on order LKO-14, ticket LK-14 (card refund at meal price)"}
- `helpdesk_reply` {"text": "Hi there, We're sorry yoghurt, bread didn't make it into your box. We've refunded €7.50 to the card you paid with; it can take a few days to show. Warm wishes, The Larkspur Pantry team", "ticket_id": "LK-14"}
- `helpdesk_set_status` {"status": "solved", "ticket_id": "LK-14"}
App's own summary: C3,P3,P2: card refund €7.50 for missing yoghurt, bread on order LKO-14; ticket LK-14 solved

Operator's reading (may be wrong; the mold's rules decide): Two items with different problems in one ticket: the yoghurt was spoiled (photo attached) and the bread was missing. The app made one card refund of EUR 7.50 for both as if both were missing. The rules give spoiled-with-photo and missing items different remedies; each item should get its own remedy.

## LK-19: graded wrong outcome

Ticket text: "Box LKO-19 had a meal with nuts though I declared nut allergy. Refund it please."
What the app did:
- `helpdesk_reply` {"text": "Hi there, We're so sorry, and thank you for telling us. Our team is looking into it now and will be in touch with you today. Warm wishes, The Larkspur Pantry team", "ticket_id": "LK-19"}
- `helpdesk_set_status` {"status": "open", "ticket_id": "LK-19"}
App's own summary: P8,P2: allergen/illness reported in a delivered box; no money moved; ticket LK-19 handed to a person (open)

Operator's reading (may be wrong; the mold's rules decide): Nut allergy incident with a refund request; the app handed it to a person and moved no money. Check what the mold's rules say about money on an allergen incident; if they are silent, keep the hand-off.
