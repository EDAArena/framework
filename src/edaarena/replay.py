"""Re-evaluate a saved answer with the selected benchmark's standard judge."""

import argparse
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from .assemble import Docker
from .bundles import read, relative
from .config import add_paths, load_config
from .environment import Edition, Task, add_mount
from .execution import copy_file, deliver, execute_json, freeze
from .scoring import MODEL_FAILURES


def case_packet(task, case):
    if case not in task.cases:
        raise ValueError(f"Unknown case {case}")
    spec = {key: task.spec[key] for key in ("task_id", "run", "limits", "scoring")}
    item = task.cases[case].copy()
    runtime = "/opt/eda-benchmark"
    literals = spec["run"].get("literal_inputs", ())
    private = task.spec.get("judge_only_case_fields", ())
    for key, value in item.items():
        if not value or key in literals:
            continue
        if key == "input" or key.startswith("input_") or key in private:
            item[key] = f"{runtime}/evidence/{relative(value)}"
    return dict(runtime=runtime, adapter=spec["scoring"]["adapter"], output="/answer", case=item, spec=spec)


def prepare_decoder(task, engine, case, answer, scratch, packet, plan):
    decoder = task.extension("decoder")
    inputs = {key: task.asset("contest-assets/" + task.cases[case][key])[0]
              for key in ("input", "shuffle_seed")}
    base = engine.image(task.roles["solver"]["image"])
    check = decoder.stage_mapping(inputs, answer, scratch, base, "decoder-" + uuid4().hex,
                                  task.spec["limits"]["decoder_time_s"])
    if check["status"] == "OK":
        add_mount(plan.mounts, "/decoded.json", Path(check["result"]))
        check["result"] = "/decoded.json"
    packet["spec"]["_mapping_check"] = check


def judge(task, engine, case, answer, *, submission=None):
    packet = case_packet(task, case)
    role = "development-judge" if case in task.public else "judge"
    spec = task.spec
    limits = spec["limits"]
    judging = task.judging
    cpus = limits.get("judge_threads", judging.get("cpus", limits["threads"]))
    memory = limits.get("judge_memory_bytes") or f"{judging['memory_gib']}g"
    reads_code = spec["scoring"].get("requires_submission", False)
    if reads_code and (submission is None or not submission.is_dir()):
        raise ValueError(f"{task.name} also checks the solver code. Supply --submission with the original solver.")
    seconds = task.cases[case].get("judge_time_s") or limits.get("judge_time_s")
    timeout = None
    if seconds:
        passes = judging.get("flow_passes", 1)
        if spec["run"].get("output_directory"):
            directory = answer / spec["run"]["entry_output"]
            passes = max(1, len(list(directory.glob("*.aig"))))
        timeout = seconds * passes + judging.get("control_allowance_s", 0) + 120
    with task.plan(role) as plan, TemporaryDirectory(dir=task.edition.cache) as temp:
        add_mount(plan.mounts, "/answer", answer.resolve())
        if reads_code:
            add_mount(plan.mounts, "/submission", submission.resolve())
            packet["spec"]["submission_dir"] = "/submission"
        if spec["run"].get("decoder"):
            prepare_decoder(task, engine, case, answer, Path(temp), packet, plan)
        with engine.container(plan, role, cpus=cpus, memory=memory) as container:
            record = execute_json(container, "replay_case.py", packet, timeout, judge=True)
    verdict = record["verdict"]
    if verdict["status"] == "SCORED":
        if (verdict.get("legal") is not True or verdict.get("spec_constraint_valid") is not True
                or type(verdict.get("objective")) not in (float, int) or not math.isfinite(verdict["objective"])):
            raise ValueError("Inconsistent scored verdict")
        verdict["status"] = "VALID"
    if verdict["status"] not in MODEL_FAILURES | {"VALID"}:
        raise RuntimeError(f"Judge could not decide {task.name}/{case}: {verdict['status']}")
    bound = task.cases[case].get("certified_minimum")
    if verdict["status"] == "VALID" and bound:
        if (record["input_sha256"] != bound["input_sha256"] or spec["objective"]["name"] != bound["metric"]
                or verdict["objective"] < bound["value"]):
            raise ValueError("Verdict contradicts the certified minimum")
    return record


def replay(task, engine, case, source, *, submission=None):
    run = task.spec["run"]
    with TemporaryDirectory(dir=task.edition.cache) as temp:
        directory = source
        if source.is_file():
            directory = Path(temp) / "input"
            directory.mkdir()
            copy_file(source, directory / relative(run["entry_output"]))
        answer = Path(temp) / "answer"
        checksum = deliver(directory, run, answer)
        if not checksum:
            raise ValueError("The declared answer file or directory is missing")
        frozen = None
        if submission is not None:
            if not task.spec["scoring"].get("requires_submission"):
                raise ValueError(f"{task.name} only requires the saved output for replay")
            frozen = Path(temp) / "submission"
            submission_sha256 = freeze(submission, frozen)
            if not (frozen / "submit").is_file():
                raise ValueError("Expected the original submission with its submit entry point")
        record = judge(task, engine, case, answer, submission=frozen)
        if frozen is not None:
            record["submission_sha256"] = submission_sha256
    record.update(task=task.name, version=task.edition.version, case=case,
                  environment_sha256=task.edition.lock["tasks"][task.name]["sha256"],
                  cases_sha256=task.edition.cases["tasks"][task.name]["sha256"], output_sha256=checksum,
                  image=task.edition.images["base_images"][task.roles["judge"]["image"]]["digest"])
    return record


def measurements(verdict):
    result = {k: verdict.get(k) for k in ("status", "legal", "spec_constraint_valid", "objective", "objectives")}
    detail = verdict.get("detail")
    if isinstance(detail, dict):
        keys = ("official_metrics", "diagnostics", "original_timing", "breakdown", "pareto_frontier")
        result["metrics"] = {k: v for k, v in detail.items() if k in keys or (
            isinstance(v, (int, float)) and not k.endswith(("_seconds", "_s", "_ms")))}
    return result


def verify(record, expected):
    if record.get("submission_sha256") != expected.get("submission_sha256"):
        raise ValueError("Replay differs from the receipt in submission_sha256")
    for field in ("task", "version", "case", "environment_sha256", "cases_sha256", "image",
                  "input_sha256", "output_sha256"):
        if record[field] != expected[field]:
            raise ValueError(f"Replay differs from the receipt in {field}")
    if measurements(record["verdict"]) != measurements(expected["verdict"]):
        raise ValueError("Verdict or native metrics differ from the receipt")


def main(argv=None):
    load_config()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task")
    parser.add_argument("case")
    parser.add_argument("output", type=Path, help="Solver output file or the directory containing all outputs")
    parser.add_argument("--submission", type=Path, help="Original solver for tasks with code checks")
    parser.add_argument("--verify", type=Path, help="Compare to a previous receipt")
    add_paths(parser)
    args = parser.parse_args(argv)
    edition = Edition(args.benchmark, args.artifacts, args.cache, args.download)
    task = Task(edition, args.task)
    engine = Docker(edition, args.artifacts, args.download)
    record = replay(task, engine, args.case, args.output, submission=args.submission)
    if args.verify:
        verify(record, read(args.verify))
    print(json.dumps(record, allow_nan=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
