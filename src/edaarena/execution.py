"""Freeze a submission and execute its declared command on isolated inputs."""

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory

from .bundles import digest, relative
from .environment import add_mount

SEEDS = {"TASK.md", "dev", "devscore", "devtool", "smoke-submit"}


def tree_digest(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Expected a frozen directory")
    value = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Invalid file in frozen directory: {path.name}")
        value.update(path.relative_to(root).as_posix().encode() + b"\0")
        if path.is_file():
            value.update(b"x" if path.stat().st_mode & 0o111 else b"f")
            value.update(digest(path).encode())
        else:
            value.update(b"d")
    return value.hexdigest()


def writable_dir(path):
    path.mkdir(mode=0o755, parents=True)
    if os.getuid() == 0:
        os.chown(path, 1000, 1000)
    return path


def copy_file(source, target, executable=False):
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Expected a regular file: {source.name}")
    with source.open("rb") as src, target.open("xb") as dest:
        shutil.copyfileobj(src, dest, 1024 * 1024)
    target.chmod(0o755 if executable or source.stat().st_mode & 0o111 else 0o644)


def excluded(name):
    return name in {".git", ".env", "__pycache__"} or name.startswith(".env.")


def copy_tree(source, target, *, submission=False, workspace=False):
    """Follow only relative links to files in a stopped development workspace."""
    root = source.resolve(strict=True)
    if target.resolve().is_relative_to(root):
        raise ValueError("Submission and destination overlap")
    target.mkdir(mode=0o755)
    pending = [(source, target)]
    while pending:
        src, dest = pending.pop()
        for child in src.iterdir():
            name = child.name
            if workspace and src == source and name in SEEDS:
                continue
            if submission and excluded(name):
                continue
            output = dest / name
            if child.is_symlink():
                if not submission or os.path.isabs(os.readlink(child)):
                    raise ValueError(f"Unsupported link in submission: {name}")
                try:
                    resolved = child.resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise ValueError(f"Broken link in submission: {name}") from exc
                if not resolved.is_relative_to(root) or not resolved.is_file():
                    raise ValueError(f"Link outside the submission: {name}")
                if any(excluded(p) for p in resolved.relative_to(root).parts):
                    raise ValueError(f"Link to excluded file: {name}")
                child = resolved
            if child.is_dir():
                output.mkdir(mode=0o755)
                pending.append((child, output))
            else:
                copy_file(child, output)


def freeze(source, target, *, workspace=False):
    if source.is_symlink() or excluded(source.name):
        raise ValueError("Expected a directory or executable file")
    if source.is_file():
        target.mkdir(mode=0o755)
        copy_file(source, target / "submit", executable=True)
    elif source.is_dir():
        copy_tree(source, target, submission=True, workspace=workspace)
    else:
        raise ValueError("Submission path does not exist")
    return tree_digest(target)


def invocation(task, case, mode=None):
    """Build argv without shell interpolation. Input paths come from the allowlisted view."""
    row = task.cases[case]
    run = task.spec["run"]
    limits = task.spec["limits"]
    settings = run["single_thread"] if mode == "single_thread" else {}
    seconds = row.get("time_s") or limits.get("time_s")
    if case not in task.public:
        seconds = settings.get("time_s", seconds)
    threads = int(settings.get("threads", limits["threads"]))
    if not seconds or not math.isfinite(seconds) or seconds <= 0 or threads <= 0:
        raise ValueError(f"Invalid solver limits for {task.name}/{case}")
    memory = limits.get("memory_bytes") or int(limits.get("memory_gb", 128) * 1024 ** 3)
    view = task.layout["solver"][case]
    arguments = dict(view["arguments"])
    for key in run.get("literal_inputs", []):
        arguments[key] = str(row[key])
    arguments["output_dir"] = "/out"
    arguments["output"] = "/out/" + str(relative(run["entry_output"]))
    argv = [str(value).format_map(arguments) for value in settings.get("command", run["command"])]
    if argv[0] != "./submit":
        raise ValueError(f"Unexpected submission entry point: {argv[0]}")
    for key, path in view["arguments"].items():
        if not path:
            continue
        if path.startswith("/in/"):
            member = relative(path[4:]).as_posix()
            allowed = view["files"].keys() | view.get("links", {}).keys()
            if any(n == member or n.startswith(member + "/") for n in allowed):
                continue
        elif path.startswith("/") and path[1:] in task.layout["roles"]["solver"]:
            continue
        raise ValueError(f"Missing solver input: {case}/{key}")
    return dict(argv=argv, seconds=seconds, threads=threads, memory=memory,
                observe=bool(run.get("trace_processes")))


def execute_json(container, program, data, timeout, *, judge=False):
    interpreter = "/opt/eda-judge/venv/bin/python" if judge else "python3"
    command = ["docker", "exec", "-i", "-w", "/work" if judge else "/sub", container,
               interpreter, "-IB", "-c", Path(__file__).with_name(program).read_text()]
    result = subprocess.run(command, input=json.dumps(data, allow_nan=False), text=True,
                            capture_output=True, timeout=timeout)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError(f"Container execution failed ({result.returncode}): {result.stderr[-1200:]}")
    response = json.loads(result.stdout)
    if "error" in response:
        raise RuntimeError(response["error"])
    return response


def solve(task, engine, case, submission, output, mode=None):
    request = invocation(task, case, mode)
    with task.plan("solver", case) as plan:
        add_mount(plan.mounts, "/sub", submission.resolve())
        with engine.container(plan, "solver", cpus=request["threads"], memory=request["memory"],
                              writable={"/out": output.resolve()}) as container:
            timing = execute_json(container, "solver.py", request, request["seconds"] + 120)
    limits = task.spec["limits"]
    if timing["timed_out"]:
        if limits.get("after_timeout") != "evaluate":
            timing["status"] = "TIMEOUT"
    elif timing["solver_returncode"] and (limits.get("after_exit") != "evaluate" or "launch_error" in timing):
        timing["status"] = "CRASH"
    return timing


def deliver(output, run, destination=None):
    """Hash the declared answer, optionally copying it to a new delivery directory."""
    if destination is not None:
        destination.mkdir(mode=0o755)
    entry = run["entry_output"]
    hashes = {}
    if not output.is_dir() or output.is_symlink():
        raise ValueError("Expected an output directory")
    for name in [entry, *run.get("optional_outputs", [])]:
        if relative(name).name != name:
            raise ValueError("Invalid answer name")
        source = output / name
        try:
            mode = source.lstat().st_mode
        except FileNotFoundError:
            if name == entry:
                return None
            continue
        target = destination / name if destination is not None else source
        if stat.S_ISDIR(mode) and name == entry and run.get("output_directory"):
            if destination is not None:
                copy_tree(source, target)
            hashes[name] = tree_digest(target)
        elif stat.S_ISREG(mode) and not (name == entry and run.get("output_directory")):
            if destination is not None:
                copy_file(source, target)
            hashes[name] = digest(target)
        else:
            raise ValueError(f"Invalid answer type for {name}")
    if len(hashes) == 1:
        return hashes[entry]
    raw = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def evaluate_case(task, engine, case, submission, destination):
    from .replay import judge

    def run(mode=None):
        row = {"case_id": case}
        if not (submission / "submit").is_file():
            return dict(row, status="NO_SUBMISSION")
        with TemporaryDirectory(dir=task.edition.cache) as temp:
            output = writable_dir(Path(temp) / "out")
            row.update(solve(task, engine, case, submission, output, mode))
            if "status" in row:
                return row
            answer = destination / (mode or "answer")
            try:
                checksum = deliver(output, task.spec["run"], answer)
            except (ValueError, PermissionError):
                return dict(row, status="INVALID")
            if checksum is None:
                return dict(row, status="NO_OUTPUT")
            row["output_sha256"] = checksum
        record = judge(task, engine, case, answer, submission=submission)
        row.update(input_sha256=record["input_sha256"], judge_seconds=record["judge_seconds"])
        row.update(record["verdict"])
        scoring = task.spec["scoring"]
        if row["status"] == "VALID" and scoring.get("type") == "multi_objective":
            from .validator import check_objectives
            vector = dict(row["objectives"])
            objectives = scoring["objectives"]
            if "solver_s" in objectives:
                vector["solver_s"] = row["solver_runtime_s"]
            row["objectives"] = check_objectives(vector, required=objectives)
        return row

    if "single_thread" not in task.spec["run"]:
        return run()
    modes = {mode: run(mode) for mode in ("single_thread", "eight_thread")}
    return dict(modes["eight_thread"], solver_runs=modes)
