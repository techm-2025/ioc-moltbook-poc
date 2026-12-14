# vendor/ioc_concord

Unmodified copy of `packages/ioc-concord/src/ioc_concord/` (CONCORD wire version 0.3.0, Apache-2.0,
Copyright 2026 Cisco Systems, Inc. and its affiliates) from
https://github.com/ioc-project/cognition-protocols at commit `45dd6cff9fa4188c5aa8de40bfdcf963bd1643cd`.

Stdlib only, Python >= 3.11. No longer used to run CONCORD: both the initiator (`bridge/`) and the Hermes
`concord_room` plugin's four participants now drive the real upstream `vendor/concord-0.2/` scripts as
subprocesses instead (`bridge/concord_script_runner.py`, `hermes/.../concord_room/receiver02.py`). This 0.3
library is still imported by the dropped code each side kept alongside the switch -- `bridge/concord_runner.py`
and `hermes/.../concord_room/node.py` (the latter still loaded by the platform's own dependency check at
startup) -- removing which is a separate follow-up. `LICENSE.txt` is the upstream Apache-2.0 license.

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

# vendor/concord-0.2

Unmodified copies of three whole upstream items, used in place of `vendor/ioc_concord` (0.3.0) wherever CONCORD 0.2 itself runs
(the bridge's CONCORD initiator, the Hermes `concord_room` plugin's receiver):

- `concord-initiator/` = `protocols/concord/skills/concord-initiator/` (concord-initiator, Apache-2.0, Copyright 2026 Cisco
  Systems, Inc. and its affiliates), from https://github.com/ioc-project/cognition-protocols at commit `22d36f8`. Script:
  `scripts/concord_initiator.py` (`init`, `handle`, `watchdog`, `mark-missing`, `status`).
- `concord-receiver/` = `protocols/concord/skills/concord-receiver/` (concord-receiver, same commit, same license and copyright).
  Script: `scripts/concord_receiver.py` (`observe`/`handle`, `answer`, `due`).
- `ioc_concord/` = `packages/ioc-concord/src/ioc_concord/` (ioc-concord 0.1.0, same license and copyright), from the same
  repository at commit `fb0b674`.

**Import layout.** Both 0.2 skill scripts are self-contained: each carries its own generated, bundled copy of ioc_concord 0.1.0
inline (look for the `# >>> BUNDLED ioc_concord 0.1.0 [...]` / `# <<< END BUNDLED ioc_concord` markers near the top of each
file) and has no runtime `import ioc_concord` / `from ioc_concord import ...` statement. So running either script needs
nothing on `PYTHONPATH` and no `ioc_concord` install: `python3 <path-to>/concord_initiator.py ...` (or `concord_receiver.py`)
works as-is, including under `python3 -I` (ignoring the environment and site packages). The vendored `ioc_concord/` package
here is the *source* the scripts were bundled from (kept for reference and so a future script generated the same way can
reuse it); nothing in `concord-0.2/` imports it at runtime, and `bridge/skill_calls.concord02_path` resolves only the two
script paths, not the library.

**Where it lands:**

- Bridge image: `/app/_vendor/concord-0.2/{concord-initiator,concord-receiver}/...` (`bridge/Dockerfile`,
  `COPY --from=vendor concord-0.2 /app/_vendor/concord-0.2`, the `vendor` named build context).
- Each agent's `concord_room` plugin: `$HERMES_HOME/plugins/concord_room/_vendor/concord-0.2/...`
  (`hermes/agent-seed.sh`, copied from `$VENDOR/concord-0.2` i.e. `./vendor/concord-0.2` mounted at `/opt/vendor`).
- `bridge/skill_calls.concord02_path("initiator" | "receiver")` finds the right script in either layout: it looks under
  `_vendor/concord-0.2/...` first (both of the above), then `../vendor/concord-0.2/...` (running from this repo's
  `bridge/` directory, with `vendor/` as its sibling, e.g. in tests).

To upgrade: replace the three folders from a newer commit, update the commits above, run the tests (`bridge/tests/`).

