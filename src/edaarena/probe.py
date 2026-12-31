"""Runs inside a clean container. Only the selected role's public interface is tested."""

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys


def require(ok, field):
    if not ok:
        raise RuntimeError(f"Invalid container environment: {field}")


def main():
    role, task, raw = sys.argv[1:]
    spec = json.loads(raw)
    require(os.getuid() != 0, "container user")
    require(not Path("/var/run/docker.sock").exists(), "Docker socket")
    for path in spec["mounts"]:
        require(os.statvfs(path).f_flag & os.ST_RDONLY, f"writable mount {path}")
    for path in ("/case-development", "/case-data", "/in", "/opt/eda-benchmark", "/eda-blackbox.py",
                 "/devtask", "/devtool", "/devjudge", "/dev-feedback", "/eda-judge-tools", "/task.md"):
        require(os.path.lexists(path) == (path in spec["mounts"]), path)
    if role == "agent":
        require(Path("/work/TASK.md").read_bytes() == Path("/task.md").read_bytes(), "task statement")
        require(os.access("/work/devscore", os.X_OK), "devscore")
        require(os.access("/work/smoke-submit", os.X_OK), "smoke-submit")
        require(Path("/work/dev").samefile("/devtask"), "development inputs")
        for root in ("/devtask", "/devjudge", "/devtool"):
            for path in Path(root).rglob("*"):
                require(path.exists(), path)
    elif role == "solver":
        require(any(Path("/in").iterdir()), "missing case")
        for path in Path("/in").rglob("*"):
            require(path.exists(), path)
    elif role in ("judge", "development-judge"):
        sys.path.insert(0, "/opt/eda-benchmark/evidence/benchmark")
        module = importlib.import_module("adapters." + task)
        require(callable(module.score), "score adapter")
        if role == "judge":
            for entry in Path("/opt/eda-benchmark").rglob("*"):
                if entry.is_symlink():
                    require(entry.is_file(), entry)
    results = {}
    for name, command in spec["checks"].items():
        run = subprocess.run(command, stdin=subprocess.DEVNULL, text=True, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=60)
        require(run.returncode == 0, f"{name}: {run.stdout[-500:]}")
        results[name] = run.stdout.strip()[:160]
    print(json.dumps(dict(task=task, role=role, mounts=len(spec["mounts"]), checks=results)))


if __name__ == "__main__":
    main()
