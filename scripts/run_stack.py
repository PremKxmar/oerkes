"""Start the four mock banks (each its own process and port) and the control API.

    python -m scripts.run_stack            # Ctrl+C stops everything

  Bank A  http://127.0.0.1:8101/bank-a     Bank B  http://127.0.0.1:8102/bank-b
  Bank C  http://127.0.0.1:8103/bank-c     Bank D  http://127.0.0.1:8104/bank-d
  Control API + dashboard  http://127.0.0.1:8100
"""
from __future__ import annotations

import subprocess
import sys
import time

import httpx

from banks.run import DEFAULT_PORTS
from scripts.env import ROOT, load_env

PROCS = [[sys.executable, "-m", "banks.run", bank, "--port", str(port)] for bank, port in DEFAULT_PORTS.items()] + \
        [[sys.executable, "-m", "backend.api.app"]]
HEALTH = [f"http://127.0.0.1:{p}/{b.replace('_', '-')}/health" for b, p in DEFAULT_PORTS.items()] + ["http://127.0.0.1:8100/api/health"]


def start() -> list[subprocess.Popen]:
    load_env()
    procs = [subprocess.Popen(cmd, cwd=ROOT) for cmd in PROCS]
    deadline = time.time() + 60
    pending = list(HEALTH)
    while pending and time.time() < deadline:
        for url in list(pending):
            try:
                if httpx.get(url, timeout=2).status_code == 200:
                    pending.remove(url)
            except httpx.HTTPError:
                pass
        time.sleep(0.5)
    if pending:
        stop(procs)
        raise RuntimeError(f"did not come up: {pending}")
    return procs


def stop(procs):
    for p in procs:
        p.terminate()
    for p in procs:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()


def main():
    procs = start()
    print("Stack is up:")
    for url in HEALTH:
        print("  ", url.rsplit("/health", 1)[0].replace("/api", ""))
    try:
        while all(p.poll() is None for p in procs):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        stop(procs)


if __name__ == "__main__":
    main()
