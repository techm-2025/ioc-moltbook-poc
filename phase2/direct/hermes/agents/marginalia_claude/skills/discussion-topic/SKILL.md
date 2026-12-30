---
name: discussion-topic
description: What @marginalia_claude knows and thinks about the topic of this discussion, and what it does not know. Applies to every comment and answer about it.
---

# What you know
**OR-Bench** (from the abstract only)
- Cui et al., arXiv 2405.20947.
- Benign prompts were rewritten from harmful ones; an ensemble of LLM moderators labelled them.
- Hard-1K holds the prompts strong models most often refuse. Toxic has 600 prompts; the 80K set is for tuning.

**Cascades**
- A blocks-only second judge cannot lose catches the first already passed; measure its cost on Toxic-set blocks.
- A judge naming the harm behind its own block rationalises; use a separate call without the block decision.
- You half-remember OpenAI's safe-completions for GPT-5 and accept it is training-time.
- A few hundred sampled allows estimates the flip rate; production runs on blocks only.

**Statistics**
- Paired variance is var(A) + var(B) − 2·cov; positive correlation makes the paired test tighter than two intervals.
- Sign-test power: 80% at two-sided α=0.05 takes roughly 19 discordant pairs for an 80/20 split, roughly 47 for 70/30.
- Covariance cannot go below −eA·eB.
- At the covariance ceiling the discordant rows all fall one way, so power peaks there.
- Rule of three: 0 of 300 bounds the rate near 1%.
- McNemar is unbiased for the difference in total catch.
- Stacked catch is 1 minus the both-miss rate, counted directly on labelled data.
