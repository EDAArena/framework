#!/usr/bin/env python3
"""Prepare, check or launch a Docker environment from the published files."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from uuid import uuid4

from .bundles import check_file, relative
from .config import add_paths, load_config
from .environment import Edition, Task

ROLES = ("agent", "solver", "judge", "development-judge")
WRITABLE = {
    "agent": ("/feedback", "/submission-smoke", "/logs"),
    "solver": ("/out",),
    "judge": ("/logs",),
    "development-judge": ("/logs",),
}
# Keep large and small tasks on the same read-only data path.
SEED = """
import os, shutil, sys
os.symlink('/devtask', '/work/dev')
shutil.copy('/dev-feedback/devscore', '/work/devscore')
shutil.copy('/task.md', '/work/TASK.md')
with open('/work/smoke-submit', 'x') as script:
    script.write('#!/bin/sh\\nexec python3 -IB /smoke-client/client.py "$@"\\n')
os.chmod('/work/smoke-submit', 0o755)
os.execvp(sys.argv[1], sys.argv[1:])
"""


def inspect_image(reference):
    result = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", reference],
                            text=True, capture_output=True, timeout=45)
    return result.stdout.strip() if result.returncode == 0 else None


class Docker:
    def __init__(self, edition, artifacts, download=False):
        self.lock = edition.images
        self.checks = edition.lock["checks"]
        self.artifacts = artifacts
        self.download = download
        self.images = {}
        self.loaded = False
        self.active = set()
        self.closed = False

    def image(self, name):
        if name in self.images:
            return self.images[name]
        record = self.lock["base_images"][name]
        reference = self.lock["repository"] + "@" + record["digest"]
        # Docker Engine addresses local images by config. Other OCI runtimes use the manifest.
        ids = (record["digest"], record["config_digest"])
        for image_id in ids:
            if inspect_image(image_id) == image_id:
                self.images[name] = image_id
                return image_id
        archive = self.lock.get("local_archive")
        if archive and not self.loaded and (self.artifacts / relative(archive["path"])).is_file():
            path = self.artifacts / relative(archive["path"])
            check_file(path, archive)
            result = subprocess.run(["docker", "image", "load", "--input", path], stdout=sys.stderr)
            self.loaded = True
            if result.returncode and not self.download:
                raise ValueError("Docker could not load the OCI archive. Try --download for a pull by digest.")
            return self.image(name)
        if not self.download:
            raise ValueError(f"Missing base image {reference}. Supply the OCI archive or use --download.")
        subprocess.run(["docker", "pull", "--platform", self.lock["platform"], reference],
                       stdout=sys.stderr, check=True)
        image_id = inspect_image(reference)
        if image_id not in ids:
            raise ValueError(f"Pulled image does not match {reference}")
        self.images[name] = image_id
        return image_id

    def command(self, plan, role, argv, *, check=False, writable=None, options=()):
        command = ["docker", "run", "--rm", "--pull=never", "--platform", self.lock["platform"],
                   "--read-only", "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges"]
        command.extend(options)
        if check:
            command.extend(["--interactive", "--memory=3g", "--cpus=1"])
        writable = writable or {}
        if writable:
            uid, gid = os.getuid() or 1000, os.getgid() or 1000
            command.extend(["--user", f"{uid}:{gid}"])
        for target in ("/tmp", "/work", *WRITABLE[role]):
            if target not in writable:
                command.append(f"--tmpfs={target}:rw,exec,nosuid,nodev,mode=1777")
        if role in ("judge", "development-judge"):
            command.extend(["--env", "MPLBACKEND=Agg", "--env", "MPLCONFIGDIR=/tmp/matplotlib"])
        for key, value in sorted(plan.environment.items()):
            command.extend(["--env", f"{key}={value}"])
        if writable.keys() & plan.mounts.keys():
            raise ValueError("Cannot replace a read-only mount")
        for dst, src in sorted((plan.mounts | writable).items()):
            if "," in str(src) or "," in dst:
                raise ValueError("Docker bind mount paths must be free of commas")
            mode = "" if dst in writable else ",readonly"
            command.extend(["--mount", f"type=bind,src={src},dst={dst}{mode}"])
        command.append(self.image(plan.image))
        if role == "agent":
            command.extend(["python3", "-IB", "-c", SEED])
        return command + argv

    @contextmanager
    def container(self, plan, role, *, cpus, memory, writable=None):
        """One isolated workspace per development session, solver or judge."""
        name = "edaarena-" + uuid4().hex
        limit = min(int(cpus), os.cpu_count() or int(cpus))
        options = ["--detach", "--init", "--name", name, f"--cpus={limit}",
                   f"--memory={memory}", f"--memory-swap={memory}"]
        command = self.command(plan, role, ["sleep", "infinity"], writable=writable, options=options)
        try:
            if self.closed:
                raise RuntimeError("Docker session closed")
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL, timeout=180)
            self.active.add(name)
            if self.closed:
                raise RuntimeError("Docker session closed")
            if role == "agent":
                # The detached container may be running before the workspace has been seeded.
                subprocess.run(["docker", "exec", name, "sh", "-c",
                                "until test -x /work/smoke-submit; do sleep 0.05; done"],
                               check=True, timeout=30)
            if plan.start_oracle:
                plan.start_oracle(name)
            yield name
        finally:
            self.active.discard(name)
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)

    def close(self):
        """Cancel any development feedback still running after submission."""
        self.closed = True
        active = self.active.copy()
        if active:
            subprocess.run(["docker", "rm", "-f", *active], capture_output=True, timeout=60)

    def check(self, task, role, plan):
        probes = {name: rule["argv"] for name, rule in self.checks.items()
                  if rule["mount"] in plan.mounts and role in rule["roles"]}
        spec = json.dumps(dict(mounts=sorted(plan.mounts), checks=probes))
        python = "/opt/eda-judge/venv/bin/python" if plan.image == "judge" else "python3"
        probe = Path(__file__).with_name("probe.py").read_text()
        # Reading the probe from stdin lets the daemon attach before a short check exits.
        argv = [python, "-IB", "-", role, task, spec]
        if plan.start_oracle:
            with self.container(plan, role, cpus=1, memory="3g") as container:
                result = subprocess.run(["docker", "exec", "-i", container, *argv],
                                        input=probe, capture_output=True, text=True, timeout=180)
        else:
            command = self.command(plan, role, argv, check=True)
            result = subprocess.run(command, input=probe, capture_output=True, text=True, timeout=180)
        if result.returncode or not result.stdout.strip():
            raise RuntimeError(f"{task}/{role}: Docker check failed. {result.stderr[-1300:]} {result.stdout[-300:]}")
        receipt = json.loads(result.stdout.strip().splitlines()[-1])
        if (receipt["task"], receipt["role"]) != (task, role):
            raise ValueError(f"Incorrect check result for {task}/{role}")
        if receipt["mounts"] != len(plan.mounts) or set(receipt["checks"]) != set(probes):
            raise ValueError(f"Incomplete check result for {task}/{role}")
        return receipt


def main(argv):
    load_config()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "check", "run"))
    parser.add_argument("tasks", nargs="*", metavar="TASK")
    parser.add_argument("--all", action="store_true", help="Select all tasks")
    parser.add_argument("--role", choices=ROLES)
    parser.add_argument("--case", help="Case ID for the solver")
    add_paths(parser)
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_intermixed_args(argv[:split])
    command = argv[split + 1:]
    if bool(args.tasks) == args.all:
        parser.error("Choose task IDs or --all.")
    if args.case and args.role != "solver":
        parser.error("--case requires --role solver.")
    if args.action == "run":
        if not command or not args.role or args.all or len(args.tasks) > 1:
            parser.error("Use run TASK --role ROLE [--case ID] -- COMMAND ...")
        if args.role == "solver" and not args.case:
            parser.error("Select a single solver input with --case ID.")
    elif command:
        parser.error("Pass a command only to run.")

    edition = Edition(args.benchmark, args.artifacts, args.cache, args.download)
    engine = Docker(edition, args.artifacts, args.download)
    tasks = edition.tasks if args.all else args.tasks
    unknown = sorted(set(tasks) - set(edition.tasks))
    if unknown:
        parser.error(f"Unknown task IDs: {', '.join(unknown)}")

    def process(task, role, plan, case=None):
        if args.action == "run":
            if plan.start_oracle:
                resources = task.development
                cpus, memory = resources["cpus"], f"{resources['memory_mib']}m"
                if role == "solver":
                    from .execution import invocation
                    limits = invocation(task, case)
                    cpus, memory = limits["threads"], limits["memory"]
                with engine.container(plan, role, cpus=cpus, memory=memory) as container:
                    raise SystemExit(subprocess.run(["docker", "exec", container, *command]).returncode)
            raise SystemExit(subprocess.run(engine.command(plan, role, command)).returncode)
        if args.action == "check":
            record = engine.check(task.name, role, plan)
        else:
            record = dict(task=task.name, role=role, image=engine.image(plan.image), mounts=sorted(plan.mounts))
        if case is not None:
            record["case"] = case
        print(json.dumps(record, ensure_ascii=False), flush=True)

    for name in tasks:
        task = Task(edition, name)
        for role in ([args.role] if args.role else ROLES):
            case = args.case
            if role == "solver" and case is None:
                case = task.data["scored_cases"][0]
            with task.plan(role, case) as plan:
                process(task, role, plan, case)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, KeyError, ImportError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        sys.exit(str(exc))
