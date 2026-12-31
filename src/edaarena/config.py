"""Resolve paths relative to the local invocation directory."""

import argparse
import os
from pathlib import Path

from dotenv import load_dotenv


def load_config():
    load_dotenv(Path.cwd() / ".env", override=False, interpolate=False)


def add_paths(parser):
    sibling = Path.cwd() if (Path.cwd() / "benchmark" / "edition.json").exists() else Path.cwd().parent
    parser.add_argument("--benchmark", type=Path, default=os.getenv("BENCHMARK_DIR", sibling / "benchmark"))
    parser.add_argument("--artifacts", type=Path, default=os.getenv("ARTIFACTS_DIR", sibling),
                        help="Directory containing downloaded packages and the optional OCI archive")
    parser.add_argument("--cache", type=Path, default=os.getenv("CACHE_DIR", ".cache"))
    parser.add_argument("--download", action=argparse.BooleanOptionalAction, default=os.getenv("DOWNLOAD") == "1",
                        help="Download missing images and archives")
