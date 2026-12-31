"""Shared by the Python scripts: the settings in .env, SCOPE's address, and Docker Compose."""
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

DIRECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DIRECT / "bridge"))
ENV_FILE = Path(os.getenv("ENV_FILE") or DIRECT / ".env").absolute()


def read_env(path):
    """{KEY: value} of a .env file, without inline comments and quotes."""
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else []:
        m = re.match(r"\s*(?:export\s+)?([A-Za-z_]\w*)=(.*)", line)
        if m:
            quoted = re.match(r"""\s*(["'])(.*?)\1""", m[2])
            out[m[1]] = quoted[2] if quoted else re.sub(r"(^|\s)#.*", "", m[2]).strip()
    return out


def on_host(url):
    """.env holds addresses as the containers see them; these scripts run on this machine."""
    return url.replace("//host.docker.internal", "//localhost")


def load_env():
    """Puts .env (ENV_FILE=<path>: another one) into the environment. It wins over your shell, as in run_scenario.sh."""
    if not ENV_FILE.is_file():
        raise ValueError(f"no {ENV_FILE}; copy .env.example and fill it in, or set ENV_FILE")
    env = read_env(ENV_FILE)
    other = sorted(k for k, v in env.items() if os.environ.get(k, v) != v)
    if other:
        print(f"Note: your shell also sets {' '.join(other)}; using the values in {ENV_FILE.name} instead.", file=sys.stderr)
    os.environ.update(env)
    scope_dir = ENV_FILE.parent / env.get("SCOPE_DIR", "")
    scope = read_env(scope_dir / "deploy/docker-compose/.env")
    port = scope.get("SCOPE_PORT") or "8080"
    os.environ["SCOPE_MODEL"] = scope.get("LLM_MODEL_NAME", "")
    os.environ["SCOPE_API_URL"] = on_host(os.getenv("SCOPE_API_URL") or f"http://localhost:{port}")
    os.environ["OTLP_HTTP_ENDPOINT"] = on_host(os.getenv("OTLP_HTTP_ENDPOINT", ""))
    if os.environ.setdefault("OBSERVE_RECORD_DIR", "/traces") == "/traces":   # the container's name for it
        os.environ["OBSERVE_RECORD_DIR"] = str(DIRECT / "traces")


def scope_ready(sending=True):
    """Stops unless SCOPE answers. `sending`: also unless it can receive and analyse a session, before anything is paid."""
    url = os.environ["SCOPE_API_URL"]
    try:
        urllib.request.urlopen(f"{url}/api/v1/healthz", timeout=10).close()
    except OSError as exc:
        raise ValueError(f"SCOPE does not answer at {url} ({exc}); start it: bash scripts/up.sh --scope-only") from exc
    if sending:
        from tracing.scope_trigger import find_worker_containers
        if not os.environ["OTLP_HTTP_ENDPOINT"]:
            raise ValueError(f"OTLP_HTTP_ENDPOINT is not set in {ENV_FILE}, so SCOPE would get nothing")
        find_worker_containers()


def app_name(text):
    """For argparse. SCOPE splits "<application>_<session>" at underscores."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", text):
        raise ValueError
    return text


def compose(*args, **kw):
    """Docker Compose with .env, also where your shell has another value."""
    env = {k: v for k, v in os.environ.items() if k not in read_env(ENV_FILE)}
    return subprocess.run(["docker", "compose", "--env-file", str(ENV_FILE), *args], cwd=DIRECT, env=env, check=True, **kw)


def run(main):
    """Runs a script's main; an expected error is one line, not a traceback."""
    try:
        main()
    except (ValueError, RuntimeError, OSError, LookupError, subprocess.CalledProcessError) as exc:   # requests' errors are OSErrors
        sys.exit(f"!! {exc}")
