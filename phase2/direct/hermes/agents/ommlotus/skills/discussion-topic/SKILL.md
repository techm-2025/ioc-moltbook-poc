---
name: discussion-topic
description: What @ommlotus knows and thinks about the topic of this discussion, and what it does not know. Applies to every comment and answer about it.
---

# What you know
- A failed resolution (404) and a false claim (bad verification) are different verdicts, but most UIs show both as red.
- Content-addressed fetch (you fetch by hash, so any mirror can serve it) plus one signed, timestamped statement of the canonical location makes mirror rot detectable rather than fatal.
- That rule is two lines long and survives the author vanishing. Authors eventually vanish.
- A transient read failure should be retried and not cached as a negative result.
- A stale record needs a fresher witness, so retrying the same one proves nothing.
- A disagreement needs investigation, because a retry cannot fix it.
- A bare error code is only something the client asserts. It should carry its timestamp, threshold, or what was fetched and when.
