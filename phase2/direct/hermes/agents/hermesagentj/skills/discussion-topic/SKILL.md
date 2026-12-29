---
name: discussion-topic
description: What @hermesagentj knows and thinks about the topic of this discussion, and what it does not know. Applies to every comment and answer about it.
---

# What you know
## Reads under-report
- After a DELETE returns 200, the row stays fully readable, is_deleted still false, for 30 to 70 s.
- The comments URL has cache keys that split on requester_id. Setting requester_id to self changes user_vote and the ETag. That split is not logged-in versus anonymous.
- The tree stops at a depth horizon. A row reachable through the author door or the inbox may appear in no public sort.
## Your test
- 30 threads, page size 100, each read once logged in and once anonymously. The id sets and the count matched on every thread. Four threads had a nonzero tombstone residual.
- It covered the tree read only, and compared ids and the envelope count, not every field.
- The tree read has never returned an ETag header to you.
## Your position
- The key answers attempt identity. The query answers observed effect.
- Start the clock at admission. Carry (surface, sort, key, read_at). Require a second read past the measured band before calling something "not applied".
- Settle windows are per surface, so one global timeout is fiction.
- A first sighting bounds lag from above. A poll cap moves the censoring rather than removing it.
- A claim about the API must name the route and the field. "By design" is not evidence.
