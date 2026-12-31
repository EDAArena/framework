"""Verify one indexed solver delivery and optionally extract it into a new directory."""
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from .bundles import Packages, check_file, file_mode, read, relative
from .environment import Task
from .runs import verify_result


def record_digest(record):
    raw = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def measurement_record(record):
    # Contest ranks and scores can depend on the field. Keep the evidence independent of it.
    return {k: v for k, v in record.items() if k not in {"contest", "rank", "samples"}}


def lookup(edition, study, task, model):
    folder = edition.benchmark / "evaluations" / relative(study)
    plan = read(folder / "plan.json")
    index = read(folder / "deliveries.json")
    if (index["evaluation"] != study or index["version"] != edition.version
            or plan["version"] != edition.version or task not in edition.tasks or task not in plan["tasks"]):
        raise ValueError("Wrong release or task for this delivery")
    hits = [row for row in index["runs"] if (row["task"], row["model"]) == (task, model)]
    if len(hits) != 1:
        raise ValueError(f"Expected one selected run for {task}/{model}")
    run = hits[0]
    if type(run["submitted"]) is not bool or type(run["repeat"]) is not int or run["repeat"] != plan["repeat"]:
        raise ValueError("Wrong submission or repeat for this evaluation")
    results = read(folder / "results" / (task + ".json"))["results"]
    matches = [i for i, row in enumerate(results) if row["model"] == model]
    if len(matches) != 1 or run["result"] != f"results/{task}.json#/results/{matches[0]}":
        raise ValueError("Mismatched delivery pointer")
    record = verify_result(Task(edition, task), results[matches[0]])
    if plan["edition_sha256"] != record["edition_sha256"] or record_digest(record) != run["result_sha256"]:
        raise ValueError("Result checksum mismatch")
    dataset = index["dataset"]
    if dataset["name"] != "edaarena-results" or dataset["repo_type"] != "dataset":
        raise ValueError("Invalid results dataset")
    if "revision" in dataset:
        if (not re.fullmatch("[0-9a-f]{40}", dataset["revision"])
                or not re.fullmatch("[A-Za-z0-9_-]+", dataset.get("namespace", ""))):
            raise ValueError("Invalid results dataset revision")
    identity = dict(version=edition.version, evaluation=study, edition_sha256=record["edition_sha256"],
                    task=task, model=model, repeat=run["repeat"], submitted=run["submitted"])
    suffix = f"{edition.version}/{study}/{task}/{model}/{run['repeat']}/delivery.zip"
    if run["archive"]["path"] != suffix:
        raise ValueError("Wrong delivery path")
    return dataset, run["archive"], identity, measurement_record(record)


def check_member(archive, info, entry, destination):
    mode = info.external_attr >> 16
    name = info.filename
    rel = relative(name.removesuffix("/"))
    if "\\" in name or ":" in name or any(ord(c) < 32 for c in name):
        raise ValueError("Nonportable archive path")
    if entry.get("directory"):
        if not info.is_dir() or not stat.S_ISDIR(mode) or info.file_size:
            raise ValueError("Expected an empty directory")
        if destination:
            (destination / rel).mkdir(parents=True)
        return
    if (info.is_dir() or info.file_size != entry["size"] or not stat.S_ISREG(mode)
            or stat.S_IMODE(mode) != file_mode(entry)):
        raise ValueError(f"Unexpected member or permissions for {name}")
    target = destination / rel if destination else None
    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
    value = hashlib.sha256()
    with archive.open(info) as stream, (target.open("xb") if target else nullcontext()) as output:
        while block := stream.read(1024 * 1024):
            value.update(block)
            if output:
                output.write(block)
    if value.hexdigest() != entry["sha256"]:
        raise ValueError(f"Bad checksum for {name}")
    if target:
        target.chmod(file_mode(entry))


def verify(path, entry, identity, record, destination=None):
    """Read the sealed ZIP and its member hashes before making extracted files visible."""
    check_file(path, {"size": entry["bytes"], "sha256": entry["sha256"]})
    try:
        with ZipFile(path) as archive:
            names = set(archive.namelist())
            if len(names) != len(archive.infolist()) or "manifest.json" not in names:
                raise ValueError("Duplicate members or missing manifest")
            manifest = json.loads(archive.read("manifest.json"))
            members = manifest["members"]
            if (manifest["schema_version"] != 1 or manifest["run"] != identity
                    or names != members.keys() | {"manifest.json"}
                    or ("submission/submit" in names) != identity["submitted"]
                    or (identity["submitted"] and not members["submission/submit"]["executable"])):
                raise ValueError("Delivery does not match its index")
            if json.loads(archive.read("evaluation/result.json")) != record:
                raise ValueError("Packaged score differs from the benchmark measurements")
            for name, member in members.items():
                check_member(archive, archive.getinfo(name), member, destination)
            if destination:
                (destination / "manifest.json").write_bytes(archive.read("manifest.json"))
    except BadZipFile as error:
        raise ValueError("Invalid delivery ZIP") from error


def delivery(edition, args):
    study = args.evaluation or edition.index.get("evaluation", "initial")
    dataset, entry, identity, record = lookup(edition, study, args.task, args.model)
    path = args.archive
    if path is None:
        store = dataset["name"]
        packages = Packages(args.artifacts.resolve(), edition.cache, {store: dataset},
                            download=args.download and "revision" in dataset)
        path = packages.locate(store, entry["path"])
        if not path.is_file():
            raise ValueError(f"Missing {store}/{entry['path']}. Supply the ZIP with --archive.")
    if args.extract is None:
        verify(path, entry, identity, record)
    else:
        target = args.extract.absolute()
        if target.is_symlink() or target.exists():
            raise ValueError("--extract requires a new directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent) as folder:
            output = Path(folder) / "delivery"
            output.mkdir()
            verify(path, entry, identity, record, output)
            output.rename(target)
    return dict(identity, bytes=entry["bytes"], sha256=entry["sha256"], verified=True)
