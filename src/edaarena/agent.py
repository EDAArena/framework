"""Run Mini-SWE-Agent on the host with all shell actions in the task container."""

from contextlib import contextmanager
import json
import os
import signal
import subprocess
from tempfile import TemporaryFile
import time

from .execution import writable_dir
from .feedback import feedback


SYSTEM = """Develop and test a solver for the task. Use the bash tool for every action.
Each command starts in /work. The statement is in TASK.md. Follow its interface and
leave an executable /work/submit and its helpers in /work. The final submission is
relocated to a read-only directory. Finish by executing the single command
echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT
"""


class DevelopmentEnded(BaseException):
    """The development clock also runs during model calls and tool use."""


@contextmanager
def development_clock(seconds):
    def finish(*_):
        raise DevelopmentEnded()

    previous = signal.signal(signal.SIGALRM, finish)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class Shell:
    def __init__(self, container):
        self.container = container

    def get_template_vars(self):
        return {}

    def serialize(self):
        return {}

    def execute(self, action, cwd=""):
        from minisweagent.exceptions import Submitted

        command = action.get("command")
        if not isinstance(command, str):
            return {"output": "", "returncode": 2, "exception_info": "Expected a bash command"}
        with TemporaryFile() as log:
            result = subprocess.run(["docker", "exec", "-i", "-w", "/work", self.container, "bash", "-s"],
                                    input=command.encode(), stdout=log, stderr=subprocess.STDOUT)
            size = log.tell()
            log.seek(0)
            if size > 65536:
                start = log.read(32768)
                log.seek(-32768, os.SEEK_END)
                data = start + b"\n[output truncated]\n" + log.read()
            else:
                data = log.read()
        output = data.decode(errors="replace")
        first = output.lstrip().partition("\n")[0].strip()
        if result.returncode == 0 and first == "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT":
            raise Submitted({"role": "exit", "content": "", "extra": {"exit_status": "Submitted"}})
        return {"output": output, "returncode": result.returncode, "exception_info": ""}


def usage_summary(messages):
    calls = [m.get("extra", {}).get("response") for m in messages]
    calls = [r for r in calls if isinstance(r, dict)]
    records = [r.get("usage") or {} for r in calls]
    result = {"requests": len(calls)}
    for source, field in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
        if records and all(type(r.get(source)) is int for r in records):
            result[field] = sum(row[source] for row in records)
    reads = [(r.get("prompt_tokens_details") or {}).get("cached_tokens") for r in records]
    if reads and all(type(count) is int for count in reads):
        result["cached_input_tokens"] = sum(reads)
    return result


def write_trajectory(path, messages):
    """Keep only the local conversation and tool actions, excluding client configuration."""
    with path.open("x") as stream:
        for message in messages:
            if message["role"] == "exit":
                continue
            record = {"role": message["role"], "content": message.get("content")}
            actions = message.get("extra", {}).get("actions")
            if actions:
                record["commands"] = [action["command"] for action in actions]
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def develop(task, engine, folder, model, seconds):
    if not model or seconds <= 0:
        raise ValueError("Set MODEL and a positive DEVELOPMENT_SECONDS in .env")
    os.environ["MSWEA_SILENT_STARTUP"] = "1"
    os.environ["MSWEA_GLOBAL_CONFIG_DIR"] = str(task.edition.cache / "mini-swe-agent")
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    from minisweagent import __version__
    from minisweagent.agents.default import DefaultAgent
    from minisweagent.models.litellm_model import LitellmModel

    options = {"num_retries": 0}
    if os.getenv("OPENAI_BASE_URL") and model.startswith("openai/"):
        options["api_base"] = os.environ["OPENAI_BASE_URL"]
    client = LitellmModel(model_name=model, cost_tracking="ignore_errors", model_kwargs=options)
    client.abort_exceptions = [BaseException]
    mounts = {"/work": writable_dir(folder / "workspace"),
              "/feedback": writable_dir(folder / "feedback"),
              "/submission-smoke": writable_dir(folder / "smoke")}
    resources = task.development
    with task.plan("agent") as plan, engine.container(
        plan, "agent", cpus=resources["cpus"], memory=f"{resources['memory_mib']}m", writable=mounts
    ) as container, feedback(task, mounts):
        agent = DefaultAgent(client, Shell(container), system_template=SYSTEM,
                             instance_template="{{ task }}", cost_limit=0, wall_time_limit_seconds=seconds)
        started = time.monotonic()
        try:
            with development_clock(seconds):
                result = agent.run(task=(task.root / "README.md").read_text())
            status = result["exit_status"]
        except DevelopmentEnded:
            status = "TimeExceeded"
        except Exception as exc:
            raise RuntimeError(f"Development stopped ({type(exc).__name__}). Check the model configuration.") from None
        finally:
            elapsed = time.monotonic() - started
            write_trajectory(folder / "trajectory.jsonl", agent.messages)
    return {"harness": "mini-swe-agent", "harness_version": __version__, "status": status,
            "seconds": min(seconds, elapsed), "budget_seconds": seconds, "usage": usage_summary(agent.messages)}
