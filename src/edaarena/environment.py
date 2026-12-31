"""Resolve a task into a locked base image and a set of disjoint read-only mounts."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
from math import isfinite
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import yaml

from .bundles import Packages, digest, file_mode, link_file, read, relative


@dataclass
class Plan:
    image: str
    environment: dict
    mounts: dict
    start_oracle: Callable[[str], None] | None = None


def absolute(name):
    if not name.startswith("/"):
        raise ValueError(f"Expected an absolute container path {name}")
    return relative(name[1:])


def load_module(root, name, expected):
    """Load a benchmark extension only after checking the release digest."""
    path = root / relative(name)
    if path.is_symlink() or not path.resolve().is_relative_to(root) or digest(path) != expected:
        raise ValueError(f"Unexpected benchmark extension: {name}")
    spec = spec_from_file_location(path.stem, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def add_mount(mounts, target, source):
    path = absolute(target)
    for existing in mounts:
        other = absolute(existing)
        if path.is_relative_to(other) or other.is_relative_to(path):
            raise ValueError(f"Overlapping mounts {existing} and {target}")
    if source.is_symlink() or not source.exists():
        raise ValueError(f"Invalid mount {source}")
    mounts[target] = source


def install_role(folder, files, objects):
    # Make links last so an absolute container link can never redirect host writes.
    for name, entry in files.items():
        path = folder / relative(name)
        if "directory_mode" in entry:
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(entry["directory_mode"])
        elif "sha256" in entry:
            link_file(objects[entry["sha256"]], path, entry["mode"])
    for name, entry in files.items():
        if "link" in entry:
            absolute(entry["link"])
            (folder / relative(name)).symlink_to(entry["link"])


class Edition:
    def __init__(self, benchmark, artifacts, cache, download=False):
        self.benchmark = benchmark.resolve()
        self.cache = cache.resolve()
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.index = read(self.benchmark / "edition.json")
        self.version = self.index["version"]
        self.tasks = list(self.index["tasks"])
        self.root = self.benchmark / "editions" / relative(self.version)
        root = self.root
        self.lock = read(root / "dependencies.lock.json", self.index["dependencies_sha256"])
        self.images = read(root / "images.lock.json", self.lock["images_sha256"])
        self.cases = read(root / "cases.lock.json", self.lock["cases_sha256"])
        sources = self.lock, self.cases, self.images
        if any(d["schema_version"] != 1 or d["edition"] != self.version for d in sources):
            raise ValueError("Incompatible edition or lock schema")
        names = set(self.tasks)
        if (not names or self.lock["platform"] != self.images["platform"]
                or names != self.lock["tasks"].keys() or names != self.images["task_profiles"].keys()
                or names != self.cases["tasks"].keys()):
            raise ValueError("Environment, case and image editions differ")
        for name, task in self.index["tasks"].items():
            if (relative(name).name != name or task["domain"] not in self.index["domains"]
                    or not isfinite(task["weight"]) or task["weight"] <= 0):
                raise ValueError(f"Invalid task entry: {name}")
        repositories = self.cases["repositories"] | self.lock.get("repositories", {})
        self.packages = Packages(artifacts.resolve(), self.cache, repositories, download)
        method = self.index["measurements"]
        self.measurements = load_module(self.benchmark, method["source"], method["sha256"]).measurements

    def package(self, name):
        root, manifest = self.packages.get(self.lock["packages"][name])
        if manifest["package"] != name:
            raise ValueError(f"Expected package {name}")
        return root, manifest["files"]

    def bindings(self, config):
        mounts = {}
        for name, bindings in config.get("bindings", {}).items():
            root, _ = self.package(name)
            for member, target in bindings.items():
                add_mount(mounts, target, root / relative(member))
        return mounts


class Task:
    def __init__(self, edition, name):
        self.edition = edition
        self.name = name
        record = edition.lock["tasks"][name]
        self.root = edition.benchmark / "tasks" / relative(name)
        self.metadata = edition.index["tasks"][name]
        for filename, expected in record["sources"].items():
            self.check_source(self.root / relative(filename), expected)
        self.spec = yaml.safe_load((self.root / "task.yaml").read_bytes())
        self.scale = read(self.root / "scoring.json")
        self.cases = {row["id"]: row for row in self.spec["cases"]}
        path = edition.benchmark / relative(record["manifest"])
        config = read(path, record["sha256"])
        self.development = config["development"]
        self.judging = config["judging"]
        self.roles = config["roles"]
        self.layout = read(path.with_name("layout.json"), config["layout_sha256"])
        case = edition.cases["tasks"][name]
        self.data = read(edition.benchmark / relative(case["manifest"]), case["sha256"])
        if any(item["task_id"] != name for item in (self.spec, config, self.data)):
            raise ValueError(f"Mixed task manifests for {name}")
        if (len(self.cases) != len(self.spec["cases"]) or self.cases.keys() != self.layout["solver"].keys()
                or self.cases.keys() != self.data["case_assets"].keys()):
            raise ValueError(f"Incomplete case layout for {name}")
        available = {key for key, group in self.data["groups"].items() if group is not None}
        if case["groups"].keys() != available:
            raise ValueError(f"Missing data group for {name}")
        for group, locked in case["groups"].items():
            if any(self.data["groups"][group][k] != v for k, v in locked.items()):
                raise ValueError(f"Inconsistent package for {name}/{group}")
        self.scored = self.data["scored_cases"]
        self.public = set(self.data["public"])
        hidden = set(self.data["hidden"])
        if (self.public.intersection(hidden) or self.public | hidden != self.cases.keys()
                or self.public != set(self.spec["dev_cases"]) or hidden != set(self.spec["held_cases"])
                or not self.scored or len(set(self.scored)) != len(self.scored)
                or self.scored != self.spec.get("evaluation_cases", self.spec["held_cases"])):
            raise ValueError(f"Inconsistent case scope for {name}")
        self.check_held_targets(hidden)
        for key in self.cases:
            if relative(key).name != key:
                raise ValueError(f"Invalid case ID for {name}")
        if not self.scale.get("aggregate_only"):
            expected = [(key, key in self.public) for key in self.scored]
            if [(row["name"], row["visible"]) for row in self.scale["cases"]] != expected:
                raise ValueError(f"Wrong reference order for {name}")
        self.sources = {}
        for role, files in self.layout["roles"].items():
            config = self.roles[role]
            packages = set(config["packages"]) | set(config.get("bindings", {}))
            if role != "judge" and (config["image"] == "judge" or any(p.endswith("/judge") for p in packages)):
                raise ValueError(f"Judge resources in {role} layout for {name}")
            for entry in files.values():
                if "source" in entry:
                    filename = relative(entry["source"])
                    if role != "judge" and ("judge" in filename.parts or filename == Path("runtime/judge.py")):
                        raise ValueError(f"Judge source in {role} layout for {name}")
                    source = edition.benchmark / filename
                    self.check_source(source, entry["sha256"])
                    self.sources[source] = entry["sha256"]
        for role, profile in edition.images["task_profiles"][name].items():
            if self.roles[role]["image"] != profile:
                raise ValueError(f"Wrong base for {name}/{role}")

    def check_source(self, path, expected):
        if (path.is_symlink() or not path.resolve().is_relative_to(self.edition.benchmark)
                or digest(path) != expected):
            raise ValueError(f"Source checksum mismatch for {path}")

    def check_held_targets(self, hidden):
        """A held-out label must not be identifiable through a public file alias."""
        assets = self.data["case_assets"]
        shared = {p for case in self.public for p in assets[case]["protected_sources"]}
        feedback = set(self.layout["feedback"])
        for case in hidden:
            for name in assets[case]["protected_sources"]:
                # Some tasks supply the same scoring tool for development and testing.
                if name in shared and not self.layout["anonymous"]:
                    continue
                entry = self.data["restore_asset_pack"][name]
                if entry["group"] != "judge" or name in feedback:
                    raise ValueError(f"Held-out judge data is exposed for {self.name}")
                if self.layout["anonymous"] and entry["member"] != name:
                    raise ValueError(f"An anonymous judge file is aliased for {self.name}")

    def extension(self, key):
        filename = self.spec["run"][key]
        path = self.root / relative(filename)
        return load_module(self.root, filename, self.sources[path])

    def group(self, name):
        record = self.edition.cases["tasks"][self.name]["groups"][name]
        root, manifest = self.edition.packages.get(record)
        if (manifest["task_id"], manifest["group"], manifest["version"]) != (self.name, name, self.data["version"]):
            raise ValueError(f"Mixed data groups for {self.name}/{name}")
        return root, manifest["files"]

    def asset(self, name):
        mapping = self.data["restore_asset_pack"][name]
        root, files = self.group(mapping["group"])
        member = mapping["member"]
        if member not in files:
            raise ValueError(f"Missing locked input {name}")
        return root / relative(member), 0o755 if mapping["executable"] else 0o644

    def judge(self, root, feedback):
        assets = self.layout["feedback"] if feedback else self.data["restore_asset_pack"]
        for name in assets:
            if name.startswith("contest-assets/"):
                source, mode = self.asset(name)
                link_file(source, root / "evidence" / relative(name.removeprefix("contest-assets/")), mode)

    def prepare_oracle(self, root, case):
        """Keep the generator outside the mounted views. A solver gets one query endpoint."""
        run = self.spec["run"]
        oracle = self.extension("oracle")
        if "query_input" not in run:
            row = self.cases[case if case is not None else self.spec["dev_cases"][0]]
            inputs = {key: self.asset("contest-assets/" + row[key])[0]
                      for key in ("input", "input_lib", "input_estimator")}
            return {}, partial(oracle.start, case=inputs)

        clients, programs = {}, []
        selected = self.spec["dev_cases"] if case is None else [case]
        for slot, name in enumerate(selected, 1):
            asset = "contest-assets/" + self.cases[name][run["query_input"]]
            source, mode = self.asset(asset)
            if not mode & 0o111 or asset in clients:
                raise ValueError(f"Invalid query program for {self.name}/{name}")
            programs.append(source)
            client = root / f"client-{slot}"
            oracle.write_client(client, slot)
            clients[asset] = client
        return clients, partial(oracle.start, programs=programs)

    def development_files(self, root, clients):
        public, files = self.group("public")
        if not clients:
            return public
        # The raw public package can contain the generators as well as the
        # designs. Replace them at the mount source, including all aliases.
        replacements = {self.data["restore_asset_pack"][name]["member"]: path
                        for name, path in clients.items()}
        if replacements.keys() != {name for name, item in files.items() if item["executable"]}:
            raise ValueError(f"Unexpected public query programs for {self.name}")
        for name, item in files.items():
            path = relative(name)
            link_file(replacements.get(name, public / path), root / path, file_mode(item))
        return root

    def solver(self, root, case, clients):
        if case not in self.layout["solver"]:
            raise ValueError(f"Select one case for the solver of {self.name}")
        view = self.layout["solver"][case]
        approved = self.data["case_assets"][case]
        if (set(view["files"].values()) != set(approved["input_sources"])
                or set(approved["input_sources"]).intersection(approved["protected_sources"])
                or not clients.keys() <= set(approved["input_sources"])):
            raise ValueError(f"Solver input list differs from the case manifest for {self.name}/{case}")
        for dst, name in view["files"].items():
            if name in clients:
                link_file(clients[name], root / relative(dst), 0o755)
                continue
            source, mode = self.asset(name)
            path = root / relative(dst)
            correction = self.layout["corrections"].get(name)
            if correction:
                data = source.read_bytes()
                for start, end, replacement in correction["edits"]:
                    data = data[:start] + replacement.encode() + data[end:]
                if hashlib.sha256(data).hexdigest() != correction["sha256"]:
                    raise ValueError(f"Incorrect staged input {name}")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.chmod(correction["mode"])
            elif self.layout["anonymous"]:
                # No filename, mtime or hard-link identity from another case.
                shutil.copyfile(source, path)
                path.chmod(0o444)
                os.utime(path, (0, 0))
            else:
                link_file(source, path, mode)
        for name, target in view.get("links", {}).items():
            if str(absolute(target)) not in self.layout["roles"]["solver"]:
                raise ValueError(f"Missing solver dependency {target}")
            (root / relative(name)).symlink_to(target)

    @contextmanager
    def plan(self, role, case=None):
        if role != "solver" and case is not None:
            raise ValueError("A case selection applies to the solver only")
        kind = "judge" if role == "development-judge" else role
        config = self.roles[kind]
        mounts = self.edition.bindings(config)
        files = self.layout["roles"][kind]
        objects = {item["sha256"]: self.edition.benchmark / item["source"]
                   for item in files.values() if "source" in item}
        for name in config["packages"]:
            folder, members = self.edition.package(name)
            for member, entry in members.items():
                objects[entry["sha256"]] = folder / relative(member)

        with TemporaryDirectory(prefix="view-", dir=self.edition.cache) as tmp:
            root = Path(tmp)
            install_role(root, files, objects)
            for name in config["mounts"]:
                add_mount(mounts, name, root / absolute(name))
            clients, start = {}, None
            if role in ("agent", "solver") and self.spec["run"].get("oracle"):
                clients, start = self.prepare_oracle(root, case)
            if role == "agent":
                add_mount(mounts, "/case-development", self.development_files(root / "public", clients))
                prompt = root / "task.md"
                shutil.copyfile(self.root / "README.md", prompt)
                prompt.chmod(0o444)
                add_mount(mounts, "/task.md", prompt)
            elif role == "solver":
                inputs = root / "in"
                inputs.mkdir()
                self.solver(inputs, case, clients)
                add_mount(mounts, "/in", inputs)
            else:
                cases = root / "case-data"
                cases.mkdir()
                self.judge(cases, role == "development-judge")
                add_mount(mounts, "/case-data", cases)
            yield Plan(config["image"], config["environment"], mounts, start)
