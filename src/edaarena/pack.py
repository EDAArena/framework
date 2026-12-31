"""Create a v1 environment dependency package from a directory of regular files."""

import argparse
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile

from .bundles import digest, relative


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def pack(store, prefix, name, files, *, sources=None):
    """Write a reproducible tar.zst. Use the returned descriptor in dependencies.lock.json."""
    destination = store / relative(prefix)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as workspace:
        folder = Path(workspace) / "package"
        folder.mkdir()
        archive = folder / "data.tar.zst"
        entries = {}
        command = ["zstd", "-q", "-T2", "-6", "-o", str(archive)]
        with subprocess.Popen(command, stdin=subprocess.PIPE) as compressor:
            with tarfile.open(fileobj=compressor.stdin, mode="w|", bufsize=1024 * 1024) as tar:
                for member, path in sorted(files.items()):
                    relative(member)
                    if path.is_symlink() or not path.is_file():
                        raise ValueError(f"Expected a regular file at {path}")
                    executable = bool(path.stat().st_mode & 0o111)
                    info = tarfile.TarInfo(member)
                    info.size = path.stat().st_size
                    info.mode = 0o755 if executable else 0o644
                    entries[member] = dict(size=info.size, executable=executable, sha256=digest(path))
                    with path.open("rb") as source:
                        tar.addfile(info, source)
            compressor.stdin.close()
            if compressor.wait():
                raise ValueError(f"Compression failed for {name}")
        record = dict(name=archive.name, size=archive.stat().st_size, sha256=digest(archive))
        manifest = folder / "manifest.json"
        write_json(manifest, dict(schema_version=1, package=name, sources=sources or {},
                                  files=entries, archive=record))
        descriptor = dict(store=store.name, prefix=prefix, manifest_sha256=digest(manifest), archive=record)
        if destination.exists():
            if (digest(destination / manifest.name) != descriptor["manifest_sha256"]
                    or digest(destination / archive.name) != record["sha256"]):
                raise ValueError(f"Different package already published at {destination}. Use a new version.")
        else:
            folder.rename(destination)
        return descriptor


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("store", type=Path)
    parser.add_argument("name")
    parser.add_argument("--version", default="v1")
    options = parser.parse_args()
    files = {}
    for path in options.source.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"Unsupported package entry {path}")
        if path.is_file():
            files[path.relative_to(options.source).as_posix()] = path
    if not files:
        parser.error("An environment package must contain files.")
    prefix = f"cpu/{options.name}/{options.version}"
    print(json.dumps(pack(options.store, prefix, options.name, files), indent=2))
