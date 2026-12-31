"""Measure a single invocation inside the solver container."""

import errno
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import time


def run(command, limit):
    timed_out = False
    start = time.monotonic()
    with subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL) as process:
        try:
            process.wait(timeout=max(0, limit - (time.monotonic() - start)))
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    return process.returncode, timed_out, time.monotonic() - start, None


def main():
    request = json.load(sys.stdin)
    # Keep the solver's output separate from the measurement channel.
    result_fd = os.dup(sys.stdout.fileno())
    with open(os.devnull, "wb") as sink:
        for stream in (sys.stdout, sys.stderr):
            os.dup2(sink.fileno(), stream.fileno())
    try:
        argv, limit = request["argv"], request["seconds"]
        if request.get("observe"):
            sys.path.insert(0, "/measure")
            from solver_processes import observe_solver
            rc, expired, seconds, processes = observe_solver(argv, limit, request["threads"],
                                                            dedicated_container=True)
        else:
            rc, expired, seconds, processes = run(argv, limit)
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        peak = usage.ru_maxrss * 1024
        try:
            peak = max(peak, int(Path("/sys/fs/cgroup/memory.peak").read_text()))
        except (OSError, ValueError):
            pass
        record = {
            "solver_runtime_s": limit if expired else seconds,
            "solver_peak_memory_bytes": peak,
            "solver_cpu_s": usage.ru_utime + usage.ru_stime,
            "solver_returncode": rc,
            "timed_out": expired,
        }
        if processes is not None:
            record["solver_processes"] = processes
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.EACCES, errno.ENOEXEC):
            code = 127 if exc.errno == errno.ENOENT else 126
            record = {"solver_returncode": code, "timed_out": False, "launch_error": str(exc)}
        else:
            record = {"error": str(exc)}
    except Exception as exc:
        record = {"error": str(exc)}
    with os.fdopen(result_fd, "w") as out:
        json.dump(record, out, allow_nan=False)


if __name__ == "__main__":
    main()
