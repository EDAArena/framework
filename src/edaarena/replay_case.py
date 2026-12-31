"""Run the selected adapter in the judge container."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def run(packet):
    sys.path.insert(0, str(Path(packet["runtime"]) / "evidence/benchmark"))
    import runner

    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        (root / "case.json").write_text(json.dumps(packet))
        subprocess.run([sys.executable, "-IB", "/eda-blackbox.py", scratch], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        verdict = json.loads((root / "verdict.json").read_bytes())
    timing = verdict.pop("_judge_execution")
    return {"input_sha256": runner.input_digest(packet["case"]), "verdict": verdict,
            "judge_seconds": timing["evaluator_seconds"]}


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin)), allow_nan=False))
