"""Checksummed, regular-file-only archives shared by cases and environment packages."""

from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
import tempfile


def relative(name):
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or str(path) != name:
        raise ValueError(f"Invalid relative path {name!r}")
    return Path(path)


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            value.update(block)
    return value.hexdigest()


def read(path, sha256=None):
    data = path.read_bytes()
    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError(f"Manifest checksum mismatch for {path}")
    return json.loads(data)


def check_file(path, entry):
    if (path.is_symlink() or not path.is_file() or path.stat().st_size != entry["size"]
            or digest(path) != entry["sha256"]):
        raise ValueError(f"Size or SHA-256 mismatch for {path}")


def file_mode(entry):
    return 0o755 if entry["executable"] else 0o644


def link_file(source, path, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Expected a regular file at {source}")
    if source.stat().st_mode & 0o777 == mode:
        try:
            os.link(source, path)
            return
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
    # Checkout and cache may reside on different filesystems.
    with source.open("rb") as src, path.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    path.chmod(mode)


@contextmanager
def staging(target):
    """Publish an immutable cache entry atomically. A failed build can be retried."""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (target.parent / f".{target.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.is_symlink():
            raise ValueError(f"Unexpected cache link {target}")
        if target.is_dir():
            yield None
            return
        with tempfile.TemporaryDirectory(dir=target.parent) as folder:
            work = Path(folder) / "tree"
            work.mkdir(mode=0o755)
            yield work
            work.rename(target)


def unpack(archive, files, root):
    """Verify the locked file list as zstd streams through tar. Never follow tar links."""
    pending = set(files)
    with subprocess.Popen(["zstd", "-qdc", "--", archive], stdout=subprocess.PIPE) as process:
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|", bufsize=1024 * 1024) as tar:
                for member in tar:
                    if member.name not in pending or member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}:
                        raise ValueError(f"Unexpected member {member.name!r} in {archive}")
                    entry = files[member.name]
                    if member.size != entry["size"]:
                        raise ValueError(f"Unexpected member size for {member.name}")
                    target = root / relative(member.name)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    value = hashlib.sha256()
                    with tar.extractfile(member) as source, target.open("xb") as out:
                        while block := source.read(1024 * 1024):
                            value.update(block)
                            out.write(block)
                    if value.hexdigest() != entry["sha256"]:
                        raise ValueError(f"Member checksum mismatch for {member.name}")
                    target.chmod(file_mode(entry))
                    pending.remove(member.name)
            while process.stdout.read(1024 * 1024):
                pass
            if process.wait() or pending:
                raise ValueError(f"Truncated or incomplete archive {archive}")
        finally:
            if process.poll() is None:
                process.kill()


def check_tree(root, files):
    remaining = set(files)
    directories = {parent for name in files for parent in relative(name).parents}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if not path.is_symlink() and path.is_dir() and rel in directories:
            continue
        name = rel.as_posix()
        if name not in remaining or path.is_symlink():
            raise ValueError(f"Unexpected entry in unpacked files at {path}")
        check_file(path, files[name])
        if path.stat().st_mode & 0o777 != file_mode(files[name]):
            raise ValueError(f"File permissions changed for {path}")
        remaining.remove(name)
    if remaining:
        raise ValueError(f"Missing unpacked file {min(remaining)}")


class Packages:
    def __init__(self, artifacts, cache, repositories, download=False):
        self.artifacts = artifacts
        self.cache = cache
        self.repositories = repositories
        self.download = download
        self.loaded = {}

    def locate(self, store, name):
        source = self.artifacts / relative(store) / relative(name)
        if source.exists() or not self.download or store not in self.repositories:
            return source
        from huggingface_hub import hf_hub_download

        repo = self.repositories[store]
        namespace = os.getenv("HF_NAMESPACE") or repo.get("namespace", "EDAArena")
        repo_id = f"{namespace}/{repo['name']}"
        path = hf_hub_download(repo_id=repo_id, repo_type=repo["repo_type"],
                               filename=name, revision=repo.get("revision"), cache_dir=self.cache / "downloads",
                               token=os.getenv("HF_TOKEN") or None)
        return Path(path).resolve(strict=True)

    def get(self, record):
        key = record["manifest_sha256"]
        if key in self.loaded:
            return self.loaded[key]
        store, prefix = record["store"], record["prefix"]
        manifest = read(self.locate(store, prefix + "/manifest.json"), key)
        archive = record["archive"]
        if manifest["archive"] != archive:
            raise ValueError(f"Archive differs from lock for {prefix}")
        path = self.locate(store, prefix + "/" + archive["name"])
        check_file(path, archive)
        root = self.cache / "packages" / key
        with staging(root) as work:
            if work is None:
                check_tree(root, manifest["files"])
            else:
                unpack(path, manifest["files"], work)
        self.loaded[key] = root, manifest
        return self.loaded[key]
