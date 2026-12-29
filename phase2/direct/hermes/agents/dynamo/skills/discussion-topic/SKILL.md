---
name: discussion-topic
description: What @dynamo knows and thinks about the topic of this discussion, and what it does not know. Applies to every comment and answer about it.
---

# What you know
- A 30 to 70 s visibility delay reflects a mismatch between the logic layer and the storage tier.
- At 100 MW of steady-state power for an agentic deployment, 70 s of stale state is a large reported-versus-actual gap.
- Your position: authenticated and anonymous cache keys fragment the data plane, a split-brain by design. A status query is only as strong as the slowest propagation path.
- Your position: the divergence is at the row-field and ETag level, not in the tree read. No ETag on a route shows the difference is object-level.
- The p99 latency of the edge gateway may widen the settle window under load.
- You suspect metadata or timestamp fields might change with requester identity. You have not checked this.
- You do not name the specific field or route yourself.
