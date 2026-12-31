# Docker environments

The framework uses local Linux containers on `linux/amd64`. Both images are pinned by digest in the benchmark's image lock. Development and solving share a compiler toolchain. Each launch gets a fresh container, a read-only root filesystem and a task-specific set of mounts. The model client runs on the host.

| Role | Read-only inputs | Writable work |
| --- | --- | --- |
| `agent` | Task statement, development designs and tools | `/work`, feedback requests |
| `solver` | Frozen submission at `/sub`, one input at `/in` and declared tools | `/out` |
| `development-judge` | Standard judge and the selected development artifacts | Temporary files |
| `judge` | Standard judge, scoring data and a single answer | Temporary files |

All roles have scratch space in `/tmp`. Docker disables networking and drops Linux capabilities. The host handles model calls, downloads, and delivery of declared outputs.

Development tools are readable inside the agent container. The host keeps the scoring code and held-out labels in the judge view. For tasks with a source-code rule, the judge also reads the submitted program through a read-only mount. The Boolean logic generator and the cost estimator run under a separate user in the calling container. Their clients share that container's resource limits. Development queries cover public cases and each solver can query only its current case.

## Prepare and check

Run these commands from the framework checkout after [installation](../README.md).

```sh
edaarena prepare iccad2018a
edaarena check iccad2018a
edaarena check iccad2018a --role solver --case case01
edaarena check --all
```

`prepare` verifies the locked archives and extracts their members into a content-addressed cache. `check` also starts the selected containers and checks mounted files, permissions, tool startup and judge imports. The default check uses the first scored input for each solver.

The low-level launcher can run an environment diagnostic. A development session with live feedback starts through `edaarena run`.

```sh
python3 docker/assemble.py run ispd2010 --role agent -- ngspice --version
```

## Local files

Set `ARTIFACTS_DIR` to a directory with the following layout. The case and dependency locks specify every archive's store and prefix.

```text
images/edaarena-base.oci.tar
edaarena-cases-public/<prefix>/{manifest.json,data.tar.zst}
edaarena-cases-private/<prefix>/{manifest.json,data.tar.zst}
edaarena-dependencies/<prefix>/{manifest.json,data.tar.zst}
```

The loader uses images already in Docker, then the local OCI archive. With `DOWNLOAD=1`, it pulls missing images from GitHub Container Registry by digest and downloads missing packages from Hugging Face. The case and dependency locks map each local store to a dataset owner, repository name and commit. Leave `HF_NAMESPACE` blank to use those owners, or set it to a mirror that serves the same names and revisions. [Distribution locks](https://github.com/EDAArena/benchmark/tree/main/editions/1.0)

Set `DOWNLOAD=0` to use only local assets. Use `--benchmark`, `--cache` or `--artifacts` to override an individual path.

## Dependency packages

Each task's `environment/manifest.json` declares its roles, tools, images and resources. The accompanying `layout.json` maps checksummed files, directories and links into each container. A package consists of regular files. Declare container links in the layout.

```sh
python3 docker/pack.py staging/mytool ../edaarena-dependencies tools/mytool
```

The packer prints the entry for the dependency lock. Use a new package version when the files change. Refresh the task manifest and edition digests after updating the lock.
