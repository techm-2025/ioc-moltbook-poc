#!/usr/bin/env python3
"""Offline test of the shell scripts that start and check the stack, with a fake `docker` and `curl`: nothing is started.

    python3 bridge/tests/test_scripts.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

DIRECT = Path(__file__).resolve().parents[2]
DOCKER = r"""#!/bin/bash
echo "$*" >> "$LOG"
case "$*" in
  "compose config --services") printf 'bus\nbridge\nfinanceguard\n' ;;
  "inspect -f {{.State.StartedAt}}"*) echo 2026-12-01T10:00:00Z ;;
  inspect*ioc_direct_bridge) [ -n "$WATCHER" ] && echo "$WATCHER"; [ -n "$WATCHER" ] ;;
  inspect*) echo "running healthy 0" ;;
  "ps --format {{.Label"*) echo failure-detection ;;
  exec*agent.log*) echo "2026-12-01 10:00:09" ;;
  *"conversation compose"*) echo "bob carol" ;;
  *"conversation run"*) exit 1 ;;
esac
"""


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class Scripts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copytree(DIRECT / "scripts", self.root / "scripts")
        (self.root / "bin").mkdir()
        for name, text in (("docker", DOCKER), ("curl", "#!/bin/bash\nexit 0\n"), ("sleep", "#!/bin/bash\n")):
            (self.root / "bin" / name).write_text(text)
            (self.root / "bin" / name).chmod(0o755)

    def run_script(self, *args, watcher="", env_file=""):
        (self.root / ".env").write_text(env_file)
        env = {**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "LOG": str(self.root / "log"), "WATCHER": watcher}
        done = subprocess.run(["bash", *args], cwd=self.root, env=env, capture_output=True, text=True, timeout=60)
        return done.stdout + done.stderr, (self.root / "log").read_text().splitlines()

    def test_no_watch_stops_a_watcher_that_runs(self):
        _, calls = self.run_script("scripts/up.sh", "--no-watch")
        self.assertIn("compose stop bridge", calls)
        self.assertFalse([c for c in calls if c.startswith("compose up") and "bridge" in c])
        (self.root / "log").unlink()
        self.assertNotIn("compose stop bridge", self.run_script("scripts/up.sh")[1])

    def test_a_watcher_that_is_off_is_no_failure(self):
        for watcher, failed in (("", False), ("exited - 0", False), ("restarting - 4", True), ("running unhealthy 0", True)):
            line = next(x for x in self.run_script("scripts/healthcheck.sh", watcher=watcher)[0].splitlines() if "ioc_direct_bridge" in x)
            self.assertEqual("[FAIL]" in line, failed, line)

    def test_the_health_check_reads_env_and_does_not_run_it(self):
        out, _ = self.run_script("scripts/healthcheck.sh", env_file="A=$(touch ran)\nHERMES_DASHBOARD_USER=two words\nBUS_PORT=8123  # mine\n")
        self.assertFalse((self.root / "ran").exists())
        self.assertIn("user 'two words'", out)
        self.assertIn("http://localhost:8123\n", out)

    def test_agents_do_not_stay_up_after_a_failed_conversation(self):
        for name in ("bob", "carol"):
            (self.root / f"hermes/agents/{name}").mkdir(parents=True)
            (self.root / f"hermes/agents/{name}/SOUL.md").write_text("x")
        (self.root / "thread.json").write_text(json.dumps({}))
        out, calls = self.run_script("scripts/run_conversation.sh", "thread.json", env_file="OTLP_HTTP_ENDPOINT=http://x\n")
        self.assertIn("the conversation failed", out)
        self.assertTrue(calls[-1].endswith("stop bob carol"), calls[-1])


if __name__ == "__main__":
    unittest.main()
