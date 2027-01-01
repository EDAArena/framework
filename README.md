<p align="center">
  <a href="https://edaarena.ai/"><img src="assets/wordmark.png" width="300" alt="EDA Arena: AI coding agents for chip design"></a>
</p>

# EDA Arena Framework

**Put your coding agent, or your own solver, to the test on 42 real chip design problems.** Everything runs in local Docker containers, with the same judges and scoring as the [public leaderboard](https://edaarena.ai/).

[EDA Arena benchmark](https://github.com/EDAArena/benchmark) · [Leaderboard](https://edaarena.ai/) · [Tasks](https://github.com/EDAArena/benchmark/tree/main/tasks) · [Scoring](https://github.com/EDAArena/benchmark/blob/main/SCORING.md) · [Datasets](https://github.com/EDAArena/benchmark#datasets)

Use the `edaarena` command line to reproduce scores, inspect an agent's work or test a new chip design algorithm. The benchmark repository supplies the task statements, judges, reference measurements and environment locks.

| Goal | Start here |
| --- | --- |
| Recompute the rankings from recorded measurements | [Reproduce published results](#reproduce-published-results) |
| Inspect a trajectory or replay a saved solution | [Download a run](#reproduce-published-results) · [Replay](#resume-replay-and-compare) |
| Test a solver you already have | [Evaluate a program](#evaluate-a-program) |
| Develop a solver with Mini-SWE-Agent | [Run a task](#run-a-task) |

## Install

Use Linux on x86-64 with Python 3.10 or later, Docker Engine and the `zstd` command. Place the two checkouts next to each other.

```sh
git clone https://github.com/EDAArena/benchmark.git
git clone https://github.com/EDAArena/framework.git
cd framework
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
cp .env.example .env
```

For agent runs, set `MODEL` to a Mini-SWE-Agent provider/model identifier and fill in the corresponding provider key in `.env`. For example, an OpenAI model uses `openai/<model-name>` and `OPENAI_API_KEY`. Model requests go directly from the host to the provider. Environment variables exported by the shell take precedence over `.env`.

The framework reads task definitions from `BENCHMARK_DIR` and looks for local data under `ARTIFACTS_DIR`. With `DOWNLOAD=1`, it fetches missing packages and images at the revisions pinned by the benchmark. Leave `HF_NAMESPACE` blank to use the listed dataset owners. For protected resources, set `HF_TOKEN` to a Hugging Face read token with dataset access and run `docker login ghcr.io` with a GitHub token that has `read:packages` access. [Images and data layout](docker/README.md)

## Reproduce published results

`edaarena leaderboard` reads the benchmark checkout and recomputes scores from the study measurements. It works offline without Docker or model credentials. Use `edaarena delivery` with `--download` to fetch and verify a single ZIP at the indexed revision. For offline access, place the `edaarena-results` dataset under `ARTIFACTS_DIR` or supply the ZIP with `--archive`. Use a new directory with `--extract`. [Study and delivery index](https://github.com/EDAArena/benchmark/tree/main/evaluations/initial) · [Dataset](https://huggingface.co/datasets/EDAArena/edaarena-results)

```sh
edaarena leaderboard
edaarena delivery iccad24a gpt-6.3-astra --download --extract runs/astra-cost
edaarena leaderboard runs/astra-cost/evaluation/result.json
```

To replay an existing answer with the standard judge or rerun the submitted solver, set up the task packages and images. The study records the original CLI versions and the instructions presented to each agent.

```sh
python3 -m zipfile -e runs/astra-cost/evaluation/cases/design2_e1/solver-output.zip runs/astra-answer
edaarena replay iccad24a design2_e1 runs/astra-answer
edaarena evaluate iccad24a runs/astra-cost/submission --case design2_e1
```

## Run a task

```sh
edaarena list
edaarena validate
edaarena check iccad24a
edaarena run iccad24a --case design1
edaarena run iccad24a
```

`validate` checks the edition, source digests, input interfaces and reference scores. `check` launches the task environments. The first `run` evaluates a development design. The second uses the full scoring set. Each invocation starts a separate development session.

`DEVELOPMENT_SECONDS` controls the agent's time budget per task. Development ends on submission or at the deadline. Tool execution and feedback count towards this budget. The framework stops the development container, freezes the workspace, then launches the submitted program on individual designs. The benchmark supplies each solver's CPU, memory and time limits and any judge limits.

`edaarena run --all` runs the tasks sequentially in edition order. Size the host for the selected tasks' resource requirements and leave disk space for extracted packages and solver outputs.

## Evaluate a program

Supply a directory containing an executable named `submit` and its helpers, or a single executable file. The statement in the task directory defines its arguments and output format. This path requires only the evaluation resources.

```sh
edaarena evaluate iccad24a ./my-solver --model my-solver --case design1
edaarena evaluate iccad24a ./my-solver --model my-solver
```

Repeat `--case` to select designs. A whole-task score requires exactly the edition's scored cases. Each run prints its directory under `RUNS_DIR`. This private directory contains the frozen submission, per-case outputs and verdicts, the run manifest and the final `result.json`. Agent runs also record the development time, reported token usage and conversation.

## Resume, replay and compare

```sh
edaarena resume runs/example-run
edaarena replay iccad24a design1 runs/example-run/cases/design1/answer > receipt.json
edaarena replay iccad24a design1 runs/example-run/cases/design1/answer --verify receipt.json
edaarena leaderboard runs/first-full-run runs/second-full-run
```

Replace `runs/example-run` with the run that evaluated `design1` and supply two complete runs for the local comparison. `resume` checks the frozen submission, edition, saved answers and verdicts, then evaluates missing cases. `replay` runs the standard judge on a saved answer. `--verify` checks the environment, input and output digests, verdict and native measurements.

The post-placement buffering and sizing task also checks how the solver uses the design tools. Pass its original submission directory to `replay`. The receipt includes a checksum of this directory.

```sh
edaarena replay ispd2026_bns aes_cipher_top runs/answer --submission runs/delivery/submission
```

`leaderboard` verifies each run against the edition and recomputes scores from the recorded measurements. Supply one complete result per model and task. The comparison uses the tasks completed by every model in the selection. [Scoring rules](https://github.com/EDAArena/benchmark/blob/main/SCORING.md)

## Contact

Have a question, a task to suggest or a stronger public result for an existing task? [Open a GitHub issue](https://github.com/EDAArena/benchmark/issues). It is also the place to report an error. For anything else, email [contact@edaarena.ai](mailto:contact@edaarena.ai).

## Citation and license

Please cite the EDA Arena edition used for your experiment. EDA Arena contributors license the original framework code under MIT and their documentation under CC BY 4.0. The task packages, tools and submitted programs have their own terms. [Cite EDA Arena](https://github.com/EDAArena/benchmark#citation) · [MIT license](LICENSE) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · [Sources and terms](https://github.com/EDAArena/benchmark/blob/main/NOTICE.md)
