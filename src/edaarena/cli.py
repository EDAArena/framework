"""Local command line for EDA Arena."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

from . import assemble, replay
from .bundles import digest, read, relative
from .config import add_paths, load_config
from .delivery import delivery
from .environment import Edition, Task
from .execution import invocation
from .runs import begin, finish, verify_result
from .scoring import leaderboard, net_gain


def emit(data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), flush=True)


def validate(edition):
    cases = scored = visible = 0
    for name in edition.tasks:
        task = Task(edition, name)
        if not (task.root / "README.md").read_text().strip():
            raise ValueError(f"Empty statement for {name}")
        if net_gain(task.scale, task.scale["reference"]) != 0:
            raise ValueError(f"Nonzero score at reference for {name}")
        for case in task.cases:
            invocation(task, case)
            if "single_thread" in task.spec["run"]:
                invocation(task, case, "single_thread")
            replay.case_packet(task, case)
        cases += len(task.cases)
        scored += len(task.scored)
        visible += len(set(task.scored) & task.public)
    emit({"version": edition.version, "tasks": len(edition.tasks), "cases": cases,
          "scored": scored, "visible": visible, "held": scored - visible})


def published(edition, name):
    folder = edition.benchmark / "evaluations" / relative(name)
    plan = read(folder / "plan.json")
    models = read(folder / "models.json")
    names = {model["id"] for model in models}
    if (not names or len(names) != len(models) or plan["version"] != edition.version
            or plan["edition_sha256"] != digest(edition.benchmark / "edition.json")
            or not plan["tasks"] or len(set(plan["tasks"])) != len(plan["tasks"])
            or not set(plan["tasks"]) <= set(edition.tasks)):
        raise ValueError("Incompatible evaluation plan")
    results = []
    for task_id in plan["tasks"]:
        task = Task(edition, task_id)
        data = read(folder / "results" / (task_id + ".json"))
        if len(data["results"]) != len(names) or {r["model"] for r in data["results"]} != names:
            raise ValueError(f"Incomplete submission set for {task_id}")
        results.extend(verify_result(task, record) for record in data["results"])
    summary = leaderboard(edition, results)
    if summary != read(folder / "leaderboard.json"):
        raise ValueError("Stored leaderboard differs from the measurements")
    return summary


def board(edition, args):
    if not args.results:
        name = args.evaluation or edition.index.get("evaluation")
        if not name and (edition.benchmark / "evaluations/initial/plan.json").is_file():
            name = "initial"
        return published(edition, name) if name else None
    if args.evaluation:
        raise ValueError("Choose either local results or a published evaluation")
    results = []
    for path in args.results:
        record = read(path / "result.json" if path.is_dir() else path)
        results.append(verify_result(Task(edition, record["task"]), record))
    return leaderboard(edition, results)


def run(argv):
    if argv and argv[0] in ("prepare", "check"):
        return assemble.main(argv)
    if argv and argv[0] == "replay":
        return replay.main(argv[1:])

    load_config()
    parser = argparse.ArgumentParser(prog="edaarena", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("prepare", "Prepare task data and toolchains"),
        ("check", "Check task environments in Docker"),
        ("replay", "Rejudge a saved answer and optionally verify it"),
    ):
        commands.add_parser(action, help=help_text)
    for action, help_text in (("list", "List tasks"), ("validate", "Check the task and scoring definitions")):
        add_paths(commands.add_parser(action, help=help_text))

    for action, help_text in (("run", "Develop and evaluate a solver"), ("evaluate", "Evaluate a local submission")):
        command = commands.add_parser(action, help=help_text)
        add_paths(command)
        command.add_argument("--runs", type=Path, default=os.getenv("RUNS_DIR", "runs"))
        command.add_argument("--case", action="append", dest="cases", help="One case ID. Repeat for a subset.")
        if action == "run":
            command.add_argument("task", nargs="?")
            command.add_argument("--all", action="store_true", help="Run the tasks in edition order")
            command.add_argument("--model", default=os.getenv("MODEL"))
            command.add_argument("--seconds", type=int, default=os.getenv("DEVELOPMENT_SECONDS", "43200"),
                                 help="Development clock per task in seconds")
        else:
            command.add_argument("task")
            command.add_argument("submission", type=Path, help="A program or a directory containing submit")
            command.add_argument("--model", default="local", help="Name on the local leaderboard")
    resume = commands.add_parser("resume", help="Continue evaluation of a frozen submission")
    add_paths(resume)
    resume.add_argument("folder", type=Path)
    archive = commands.add_parser("delivery", help="Verify or extract an indexed delivery")
    add_paths(archive)
    archive.add_argument("task")
    archive.add_argument("model", help="Model ID from models.json")
    archive.add_argument("--evaluation", help="Evaluation name in the benchmark checkout")
    archive.add_argument("--archive", type=Path, help="Read a local ZIP instead of the indexed dataset path")
    archive.add_argument("--extract", type=Path, help="Extract into this new directory after verification")
    rankings = commands.add_parser(
        "leaderboard", help="Recompute a leaderboard from validated measurements",
        description="Compare complete runs on their common tasks. Supply run directories or result.json files.",
    )
    add_paths(rankings)
    rankings.add_argument("results", nargs="*", type=Path, help="Local run directories or result files")
    rankings.add_argument("--evaluation", help="Evaluation name in the benchmark checkout")
    args = parser.parse_args(argv)
    edition = Edition(args.benchmark, args.artifacts, args.cache, args.download)
    if args.action == "list":
        for name in edition.tasks:
            info = edition.index["tasks"][name]
            print(f"{name}\t{info['domain']}\t{info['title']}")
        return
    if args.action == "validate":
        return validate(edition)
    if args.action == "delivery":
        return emit(delivery(edition, args))
    if args.action == "leaderboard":
        result = board(edition, args)
        if result is None:
            return rankings.print_help()
        return emit(result)

    engine = assemble.Docker(edition, args.artifacts, args.download)
    if args.action == "resume":
        folders = [args.folder]
    else:
        if args.action == "run":
            if args.all == bool(args.task) or args.all and args.cases:
                parser.error("Use run TASK [--case ID] or run --all.")
            if not args.model or args.seconds <= 0:
                parser.error("Set MODEL and a positive DEVELOPMENT_SECONDS in .env.")
        if args.task and args.task not in edition.tasks:
            parser.error(f"Unknown task {args.task}")
        names = [args.task] if args.task else edition.tasks
        folders = (begin(Task(edition, name), engine, args.runs, args.model, args.cases,
                         submission=getattr(args, "submission", None), seconds=getattr(args, "seconds", None))
                   for name in names)
    for folder in folders:
        result = finish(edition, engine, folder)
        summary = {k: result[k] for k in ("task", "model", "complete", "valid", "cases", "score") if k in result}
        emit(dict(summary, folder=str(folder)))


def main():
    try:
        run(sys.argv[1:])
    except (OSError, ValueError, KeyError, RuntimeError, ImportError, tarfile.TarError,
            subprocess.SubprocessError) as error:
        sys.exit(f"edaarena: {error}")


if __name__ == "__main__":
    main()
