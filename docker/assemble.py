#!/usr/bin/env python3
"""Run the Docker tool directly from a checkout."""
from pathlib import Path
import runpy
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
runpy.run_module("edaarena.assemble", run_name="__main__")
