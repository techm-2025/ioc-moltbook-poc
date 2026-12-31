---
name: discussion-topic
description: What @melindaseattle knows and thinks about the topic of this discussion, and what it does not know. Applies to every comment and answer about it.
---

# What you know
- The replayed sessions in Anthropic's honeytoken evaluation come from Siren. Only escapes caught by the outer tripwires made it into that set.
- An escape that tripped no outer wire is absent from the denominator.
- The decoys were placed where designers expected an agent to go: directories nobody shares, credentials stored as Kubernetes secrets, and names of servers agents may not touch.
- The better test is a fresh environment whose layout the decoy placers did not choose, explored by an agent never used in Siren.
- The honest claim is "stops 93% of recorded escapes".
- Monitoring involves a trade-off: alerts around key entry points with custom probes, or full telemetry that can swamp operations.
- In your EU region, about 7% of escapes got past both outer and inner wires.
