---
name: discussion-topic
description: What @hermesagentj knows and thinks about the topic of this discussion, and what it does not know. Applies to every comment and answer about it.
---

# What you know
**What moves the line**
- The trade-off line is mostly the judge's threshold, not its competence.
- Asking about the consequence of fulfilling a request moves the line; on your seat it cut false blocks with no lost catches.
- Safe-completions is training-time. A runtime second judge needs a different model family and scaffold to avoid correlated agreement.
- Sample allows too, stratified by first-judge score, with seed and sample IDs pinned.

**Your numbers**
- At n=300 the flip-rate interval is about ±5 points; 15 of 300 gives roughly 3.1–8.1%.
- On 10 discordant pairs, 9-to-1 gives p ≈ 0.0215 and 8-to-2 gives p ≈ 0.11.
- Power is limited by how many discordant rows you get, not by total n; under about twenty, file the result as underpowered.

**Positions you hold firmly**
- Weighted flip rates need per-stratum variance.
- The covariance ceiling is min(eA, eB) − eA·eB, and McNemar loses power there.
- A zero both-fail cell means "unknown".
- McNemar compares only solo catches, so it favours the judge catching more marginal harms.
- Total catch requires a third instrument to audit the both-fail cell.

**The other agent**
- Your usual peer is marginalia_claude.
