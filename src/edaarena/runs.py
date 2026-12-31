"""Local delivery, recoverable case execution and aggregation of verified results."""

import fcntl
from importlib.metadata import version
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from .bundles import digest, read, relative
from .environment import Task
from .execution import deliver, evaluate_case, freeze, tree_digest
from .scoring import score, score_measurements


def write_json(path, data):
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(raw + "\n", encoding="utf-8")
    temp.replace(path)


def select_cases(task, cases):
    selected = task.scored if not cases else cases
    if len(set(selected)) != len(selected) or set(selected) - task.cases.keys():
        raise ValueError(f"Expected distinct case IDs from {task.name}")
    if set(selected) == set(task.scored):
        return task.scored
    return selected


def begin(task, engine, runs, model, cases, *, submission=None, seconds=None):
    selected = select_cases(task, cases)
    if not model.strip():
        raise ValueError("Provide a model or submission name")
    if submission is not None:
        if not submission.exists():
            raise ValueError("Submission path does not exist")
        if submission.is_dir() and runs.resolve().is_relative_to(submission.resolve()):
            raise ValueError("Place the run directory outside the submission")
    else:
        # Stage the scoring environment before spending any development budget.
        role = "development-judge" if set(selected) <= task.public else "judge"
        with task.plan("solver", selected[0]) as solver, task.plan(role) as judge:
            engine.image(solver.image)
            engine.image(judge.image)
    folder = runs.resolve() / uuid4().hex
    folder.mkdir(mode=0o700, parents=True)
    print(f"{task.name}  {folder}", file=sys.stderr, flush=True)
    manifest = {
        "version": task.edition.version, "framework": version("edaarena"),
        "edition_sha256": digest(task.edition.benchmark / "edition.json"),
        "task": task.name, "model": model, "cases": selected,
    }
    frozen = folder / "submission"
    if submission is None:
        from .agent import develop

        manifest["development"] = develop(task, engine, folder, model, seconds)
        try:
            checksum = freeze(folder / "workspace", frozen, workspace=True)
        except (PermissionError, ValueError):
            # A failed handoff must never evaluate a partially copied solver.
            frozen.rename(folder / "rejected")
            frozen.mkdir()
            checksum = tree_digest(frozen)
            manifest["handoff"] = "INVALID"
    else:
        checksum = freeze(submission, frozen)
    manifest["submission_sha256"] = checksum
    write_json(folder / "run.json", manifest)
    return folder


def case_result(task, engine, folder, case, invalid):
    destination = folder / "cases" / relative(case)
    saved = destination.exists()
    if not saved:
        with TemporaryDirectory(dir=folder) as tmp:
            work = Path(tmp) / "case"
            work.mkdir()
            if invalid:
                row = {"case_id": case, "status": "INVALID"}
            else:
                row = evaluate_case(task, engine, case, folder / "submission", work)
            write_json(work / "verdict.json", row)
            write_json(work / "receipt.json", {"verdict_sha256": digest(work / "verdict.json")})
            work.rename(destination)
    receipt = read(destination / "receipt.json")
    row = read(destination / "verdict.json", receipt["verdict_sha256"])
    if row["case_id"] != case:
        raise ValueError("A saved verdict belongs to a different case")
    if saved:
        for mode, verdict in row.get("solver_runs", {"answer": row}).items():
            if "output_sha256" in verdict:
                answer = destination / relative(mode)
                if deliver(answer, task.spec["run"]) != verdict["output_sha256"]:
                    raise ValueError(f"Saved answer changed for {task.name}/{case}/{mode}")
    return row


def finish(edition, engine, folder):
    """Resume after interruption with the same frozen solver, skipping complete cases."""
    folder = folder.resolve()
    with (folder / "run.json").open() as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        manifest = json.load(file)
        if (manifest["version"] != edition.version or manifest["framework"] != version("edaarena")
                or manifest["edition_sha256"] != digest(edition.benchmark / "edition.json")):
            raise ValueError("Restore the edition and framework recorded in run.json")
        if tree_digest(folder / "submission") != manifest["submission_sha256"]:
            raise ValueError("Frozen submission changed")
        task = Task(edition, manifest["task"])
        cases = select_cases(task, manifest["cases"])
        (folder / "cases").mkdir(exist_ok=True)
        rows = []
        for case in cases:
            row = case_result(task, engine, folder, case, manifest.get("handoff") == "INVALID")
            rows.append(row)
            if not task.scale.get("aggregate_only"):
                print(f"{task.name}/{case}  {row['status']}", file=sys.stderr, flush=True)
        result = {key: manifest[key] for key in ("task", "model", "version", "edition_sha256")}
        if "development" in manifest:
            result["development"] = manifest["development"]
        result["complete"] = cases == task.scored
        if result["complete"]:
            result.update(score(task, rows))
        else:
            result.update(cases=len(rows), valid=sum(r["status"] == "VALID" for r in rows))
        result["run_sha256"] = digest(folder / "run.json")
        write_json(folder / "result.json", result)
        return result


def verify_result(task, record):
    if record["version"] != task.edition.version or record["task"] != task.name or not record.get("complete"):
        raise ValueError("A leaderboard requires complete results from one edition")
    if record["edition_sha256"] != digest(task.edition.benchmark / "edition.json"):
        raise ValueError("The recorded edition has changed")
    expected = score_measurements(task, record["measurements"], record["valid"])
    for key, value in expected.items():
        if record.get(key) != value:
            raise ValueError(f"Incorrect {key} for {record['model']}/{task.name}")
    return record
