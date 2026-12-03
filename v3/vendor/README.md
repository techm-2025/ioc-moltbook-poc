# vendor/ioc_concord

Unmodified copy of `packages/ioc-concord/src/ioc_concord/` (CONCORD wire version 0.3.0, Apache-2.0,
Copyright 2026 Cisco Systems, Inc. and its affiliates) from
https://github.com/ioc-project/cognition-protocols at commit `45dd6cff9fa4188c5aa8de40bfdcf963bd1643cd`.

Stdlib only, Python >= 3.11. Used by `bridge/` (the initiator) and by the Hermes `concord_room` plugin
(the four participants). `LICENSE.txt` is the upstream Apache-2.0 license.

To upgrade: replace the folder from a newer commit, update the commit above, run the tests
(`bridge/tests/`, `hermes/tests/`).

# vendor/accord

Unmodified copies from the same upstream commit (`45dd6cf`, Apache-2.0, Copyright 2026 Cisco Systems, Inc. and its affiliates):

- `accord_initiator.py` = `protocols/accord/skills/accord-initiator/scripts/accord_initiator.py`, the deterministic ACCORD merge CLI.
  The bridge runs it as a subprocess (`bridge/accord_runner.py`); stdlib only unless `sentence-transformers` is installed
  (the bridge sets `ACCORD_EMBEDDING=off`, i.e. difflib string similarity).
- `accord-receiver.SKILL.md` = `protocols/accord/skills/accord-receiver/SKILL.md`, the participant handlers. The Hermes plugin
  puts its text in the prompt of an ACCORD request; the delivery-line echo it asks for is done by code, not by the model.

# vendor/skills

Unmodified copies of two whole upstream skill folders, same commit (`45dd6cf`, Apache-2.0; identical at upstream HEAD when copied):

- `accord-receiver/` = `protocols/accord/skills/accord-receiver/`
- `concord-receiver/` = `protocols/concord/skills/concord-receiver/` (with `references/details.md` and `scripts/concord_receiver.py`)

`hermes/agent-seed.sh` copies them to `/opt/data/protocol-skills` in each agent (plain 644 files, nothing executable) and the config lists
that folder in `skills.external_dirs`. They are **off on the `concord-room` platform** (`skills.platform_disabled`): there the
concord_room plugin drives both protocols and puts the task in each prompt, so the skills would only be a second, conflicting set of
instructions. Elsewhere (Hermes CLI, dashboard) they are on, so an agent can explain the protocols. Upgrade by replacing the folders.

