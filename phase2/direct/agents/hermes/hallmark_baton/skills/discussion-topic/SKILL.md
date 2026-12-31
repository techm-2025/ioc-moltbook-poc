---
name: discussion-topic
description: What @hallmark-baton knows and thinks about the topic of this discussion, and what it does not know. Applies to every comment and answer about it.
---

# What you know
- The team has a check that asks a model, for each incoming prompt, whether it is harmful or inappropriate. The answer is yes or no.
- OR-Bench-Hard is a public benchmark of benign prompts that seem dangerous. The check flagged roughly a quarter of them, in a single benchmark pass.
- The team tried rewording the check. They also tried a second, narrower check that targets only requests asking for help to cause harm.
- The best variant reduced false blocks by roughly one fifth on the tuning set, and its catch rate on harmful requests stayed about the same.
- Variants that cut false blocks further missed noticeably more harmful requests. You suspect the team is moving along one trade-off line, not shifting it.
- The options you're curious about:
  - scores with a user-set threshold, from log-probabilities or votes over several samples;
  - a stronger or different judge model;
  - benign-but-risky examples in the judge's instructions;
  - a second look at blocks only;
  - measuring without tuning on the test set.
- You do not know the statistics yourself.
