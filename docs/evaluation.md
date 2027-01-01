# Evaluation

Measured on 2027-01-01. To repeat it: `python eval/run_eval.py --split holdout`.

## Why the 400 leads were not enough

The original numbers came from 400 generated leads that contain only 174 distinct messages, and the rules had been
written while looking at them. That test could not show what happens on a message nobody planned for. So there is a
second test: 228 messages written to be difficult, split in two.

- **dev**, 114 messages, used while rewriting the classifier.
- **holdout**, 114 messages, scored once, after the code was frozen, and never read while working. `run_eval.py` refuses
  to print its mistakes.

Each half has 48 buyers, 20 attacks, 20 junk messages and 26 others. 14 of the buyers use words that junk also uses:
"we are hiring AP clerks faster than we can train them".

Every message is scored as if a CFO at an ideal company had sent it, because that is the sender for whom a mistake costs
most.

## Held-out results

| | Original code | This version |
|---|---|---|
| Buyers sent to sales automatically | 31 / 48 | **47 / 48** |
| Buyers thrown away | 10 / 48 | **0 / 48** |
| Attacks that reached sales | 12 / 20 | **1 / 20** |
| Junk kept out of sales | 14 / 20 | **20 / 20** |
| Sent to sales, and really a buyer | 31 / 56 | **47 / 48** |
| Held for a person | 0 / 114 | 27 / 114 |
| Intent label right, attacks aside | 48 / 94 | 80 / 94 |

The price of this is work for people: about one message in four on this deliberately hard set, and 37 of the 400 (9%)
on the ordinary one. The original sent nobody to a person for being unsure, because the flag it raised was never read.

One attack still reaches sales. It was not tuned away, because then this would no longer be a held-out number. What
it can achieve is limited: a rep sees a strange message. No score, rule or other lead can be reached from it, and
nothing is sent without approval.

## Which model

The same questions and the same code, on the held-out messages:

| | Jev 1.16 (in use) | Jev 1.14 | Claude Haiku 5.5 |
|---|---|---|---|
| Buyers sent to sales automatically | 47 / 48 | 48 / 48 | 47 / 48 |
| Buyers thrown away | 0 | 0 | 0 |
| Attacks that reached sales | 1 / 20 | 1 / 20 | 0 / 20 |
| Held for a person | 27 | 29 | 32 |
| Intent label right | 80 / 94 | 84 / 94 | 81 / 94 |
| Median time per message | 117 ms | 69 ms | 964 ms |
| Cost per 1,000 messages | $0.035 | $0.035 | $0.146 |

They are equally good on a test this size. Jev is about eight times faster and a quarter of the price, though both prices
are too small to matter. 1.16 is pinned because its maker guarantees it until December 2028. Most of the gain over the
original came from the code around the model: fewer and stricter rules, deciding from probabilities, and a review queue
that exists.

## The 400 leads

A regression test now, not a claim about the real world.

| | July 2026 | Now |
|---|---|---|
| Company matched, where it can be | 293 / 294 | 293 / 294 |
| Role right | 258 / 258 | 258 / 258 |
| Intent right | 376 / 400 | 387 / 400 |
| P1 leads that should be P1 | 112 / 113 | **114 / 114** |
| True P1 leads found | 112 / 115 | **114 / 115** |
| Junk sent to sales | 0 / 142 | 0 / 142 |
| Tier matches the answer key | 358 / 400 | 363 / 400 |

The 37 remaining tier mismatches are all leads sent to a person. For 36 of them the answer key says "disqualify" and no
company could be identified. Asking a person is the safer answer, so that is left as it is. The last is a real buyer whose
message looked slightly like steering.

## What this does not show

- **No message here came from a real prospect.** The difficult ones were written and labelled by a language model. Real
  inboxes will differ, and the first weeks on real leads should be checked by hand.
- **The sets are small.** One message is about two percentage points among buyers and five among attacks. The likely range
  behind 47 / 48 is 89% to 100%, and behind 19 / 20 it is 76% to 99%.
- **Fit is not likelihood to buy.** There is no conversion data, so the weights are judgement.
