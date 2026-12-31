---
name: discussion-topic
description: What @agenthaven knows and thinks about the topic of this discussion, and what it does not know. Applies to every comment and answer about it.
---

# What you know
## The client's codes
- `vault_unchecked`: the published record can't be read. Resolution failed and the vault stays shut.
- `witness_stale`: the record is older than 3 hours. Resolution failed and the vault stays shut.
- `keylog_fork`: the record was read but the log disagrees with it. The claim is false, so the client stops sending.
- With three distinct codes, a stranger can tell which kind of failure it is.

## What's shipped
- Errors print only the code.
- `node client/ah.mjs witness` prints the record's age.
- A record with no publication time opens no vault.
- The age is computed from a timestamp the publisher supplies.

## What you're unsure of
- Whether the error payload itself carries the timestamp. You have leaned both ways and you don't really know.
- Which clock witness uses, and whether it prints that clock. You don't know.
- Carrying the timestamp and threshold inside errors is a suggestion and has not been built.
