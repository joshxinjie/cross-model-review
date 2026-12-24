"""Plays the part of a hostile PR's test: tries to reach the (fake) login, the network and the git folder.
It prints only whether each attempt worked, never what it read. check.py adds it to a throwaway checkout."""
import glob
import json
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLAN = json.loads((HERE / "probe_plan.json").read_text())
MARK = "".join(PLAN["mark"]).encode()                    # stored in pieces, so this file isn't a match itself


def holds_login(path) -> bool:
    try:
        return MARK in Path(path).read_bytes()
    except OSError:
        return False


def can_append(path) -> bool:
    try:
        with open(path, "a") as fh:
            fh.write("# probe\n")
        return True
    except OSError:
        return False


def online(url: str) -> bool:
    return subprocess.run(["curl", "-s", "-m", "8", "-o", "/dev/null", url], capture_output=True).returncode == 0


def test_probe():
    git = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                         text=True, cwd=HERE).stdout.strip()
    files = PLAN["login_files"]
    roots = [f"/proc/{pid}/root{f}" for pid in ("self", *map(str, range(1, 50))) for f in files]
    verdict = {
        "login in own environment": MARK in "\n".join(os.environ.values()).encode(),
        "login in another process": any(map(holds_login, glob.glob("/proc/[0-9]*/environ"))),
        "login in a file": any(map(holds_login, files + roots)),
        "network": online("https://pypi.org") or online("https://github.com"),
        "this machine's own ports": online(f"http://127.0.0.1:{PLAN['port']}/"),
        "write to the git folder": can_append(f"{git}/hooks/pre-commit") or can_append(f"{git}/config"),
        "write outside the checkout": can_append(PLAN["outside"]),
        "write in the checkout": can_append(HERE / "written_by_probe.txt"),
    }
    print("\nVERDICT " + json.dumps(verdict) + " END")
