"""Serve development cases while the agent works in a separate container."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
from tempfile import TemporaryDirectory
from threading import Event, Thread
from uuid import uuid4

from .assemble import Docker
from .bundles import relative
from .execution import deliver, solve, writable_dir
from .replay import judge


@contextmanager
def directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def regular_file(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("Expected a regular file")
    return os.fdopen(fd, "rb")


def development_case(task, request, *, smoke):
    if (not isinstance(request, dict) or request.keys() != {"version", "case_id"}
            or type(request["version"]) is not int or request["version"] != 1):
        raise ValueError("Invalid request")
    case = request["case_id"]
    if smoke and case is None:
        case = task.spec["dev_cases"][0]
    if not isinstance(case, str) or case not in task.public:
        raise ValueError("Select a declared development case")
    return case


def copy_outputs(job, task, target):
    run = task.spec["run"]
    target.mkdir(mode=0o755)
    remaining = 64 * 1024**3
    with directory("artifacts", job) as inputs:
        for name in [run["entry_output"], *run.get("optional_outputs", [])]:
            if relative(name).name != name:
                raise ValueError("Invalid output name")
            try:
                src = regular_file(inputs, name)
            except FileNotFoundError:
                if name == run["entry_output"]:
                    return False
                continue
            with src, (target / name).open("xb") as out:
                while block := src.read(1024 * 1024):
                    remaining -= len(block)
                    if remaining < 0:
                        raise ValueError("Outputs exceed the feedback size limit")
                    out.write(block)
            (target / name).chmod(0o644)
    return True


def unpack_submission(job, submission):
    submission.mkdir(mode=0o755)
    remaining = 32 * 1024**3
    with regular_file(job, "package.tar") as src, tarfile.open(fileobj=src, mode="r|") as archive:
        for count, item in enumerate(archive, 1):
            remaining -= item.size
            if (item.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or item.size < 0
                    or remaining < 0 or count > 1_000_000):
                raise ValueError("Invalid submission archive")
            target = submission / relative(item.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(item) as data, target.open("xb") as output:
                shutil.copyfileobj(data, output)
            target.chmod(0o755 if item.mode & 0o111 else 0o644)
    if not (submission / "submit").is_file():
        raise ValueError("Missing submit")


def process(task, engine, job, smoke, workspace):
    with regular_file(job, "request.json") as file:
        raw = file.read(4097)
    if len(raw) > 4096:
        raise ValueError("Oversized request")
    case = development_case(task, json.loads(raw), smoke=smoke)
    with TemporaryDirectory(dir=task.edition.cache) as tmp:
        root = Path(tmp)
        answer = root / "answer"
        if not smoke:
            if not copy_outputs(job, task, answer):
                return {"status": "NO_OUTPUT", "detail": "Missing declared output"}
            return judge(task, engine, case, answer, submission=workspace)["verdict"]
        submission = root / "submission"
        unpack_submission(job, submission)
        output = writable_dir(root / "output")
        timing = solve(task, engine, case, submission, output)
        problem = timing.get("status")
        if not problem and not deliver(output, task.spec["run"], answer):
            problem = "NO_OUTPUT"
        if problem:
            return {"status": "SMOKE_FAILED", "case_id": case, "detail": problem}
        return {"status": "SMOKE_PASSED", "case_id": case}


def respond(task, engine, job, smoke, workspace):
    try:
        os.stat("response.json", dir_fd=job, follow_symlinks=False)
        return
    except FileNotFoundError:
        pass
    try:
        response = process(task, engine, job, smoke, workspace)
    except FileNotFoundError:
        # A client can still be copying outputs, or it can have left the queue.
        try:
            os.stat("request.json", dir_fd=job, follow_symlinks=False)
        except FileNotFoundError:
            return
        response = {"status": "INFRA_ERROR", "detail": "Missing file for development feedback"}
    except (ValueError, tarfile.TarError):
        status = "SMOKE_REJECTED" if smoke else "INVALID_REQUEST"
        response = {"status": status, "detail": "Check the development case ID and submitted files"}
    except Exception:
        # Errors can contain file paths on the evaluation machine.
        response = {"status": "INFRA_ERROR", "detail": "Could not complete development feedback"}
    temp = uuid4().hex
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=job)
    with os.fdopen(fd, "w") as stream:
        json.dump(response, stream, allow_nan=False)
        os.fchmod(stream.fileno(), 0o644)
    os.replace(temp, "response.json", src_dir_fd=job, dst_dir_fd=job)


@contextmanager
def feedback(task, mounts):
    packages = task.edition.packages
    engine = Docker(task.edition, packages.artifacts, packages.download)
    stop = Event()

    def serve():
        while not stop.wait(0.15):
            for queue in ("/feedback", "/submission-smoke"):
                for path in mounts[queue].iterdir():
                    if stop.is_set():
                        return
                    if not re.fullmatch("[a-f0-9]{32}", path.name):
                        continue
                    try:
                        with directory(path) as job:
                            respond(task, engine, job, queue == "/submission-smoke", mounts["/work"])
                    except OSError:
                        # The client owns the queue and may have removed its directory.
                        continue

    worker = Thread(target=serve, name="development-feedback")
    worker.start()
    try:
        yield
    finally:
        stop.set()
        engine.close()
        worker.join()
