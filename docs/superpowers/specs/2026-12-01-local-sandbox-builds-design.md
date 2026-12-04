# Local sandbox builds: design

Date: 2026-12-01. Status: draft for owner approval.

## Problem

Daily builds skipped on 9 of the last 10 days (2026-11-21 to 2026-11-30). The build gate demands an item whose package runs on a laptop CPU. Most items in the owner's field need a GPU (MD engines, diffusion models) or an LLM (agent systems). Codex judged these items correctly, so the gate itself excludes the field's typical work. Examples: ParticleDynamics.jl (CUDA only), MaterialDTS (NVIDIA GPU), PerovAgent and mofgen (LLM agents), CUDA-Dispersion (GPU only).

The builds run on GitHub-hosted runners. These runners have no GPU, and GPU runners need a paid plan. The owner's PC has an RTX 5080 (16 GB), a Ryzen 7 9800X3D, 31 GB RAM and Ollama.

## Intent

Build the day's top item with public code and an open license, on the owner's PC, inside a sandbox. Use the PC's GPU for GPU packages and a local LLM for agent packages. Keep the Claude cost low: Haiku does most of the work and Sonnet verifies it. Publishing and the website stay unchanged. The owner should never have to step in on a normal day.

## Goals

- A build runs on most days that have an item with public code and an open license.
- GPU items run on the RTX 5080. Agent items call a local LLM served by Ollama.
- Every build runs in a fresh, throwaway container that sees no personal file.
- Haiku plans and implements. Sonnet only reviews.
- Every new setting, secret and setup step is reachable from the panel.
- `build.json`, the daily-builds repo layout and the website import stay as they are.

## Non-goals

- Building items that have no public code (concept demos from a paper's text).
- Items that need more than 16 GB of GPU memory, a cluster, or a paid non-LLM API.
- More than one build per day.
- Windows Sandbox or Hyper-V VMs (Windows 11 Home has neither).

## Anti-goals

These outcomes count as failure even if a build publishes:

- The container can read the browser profiles, `radar.db`, `config/`, the CV, or Credential Manager.
- The Claude token appears in any published file or log.
- A main-branch commit in daily-builds carries the owner's name or email.
- A build breaks the daily digest, podcast or email. (The email waits for the build, as today; see Scheduling.)

## Approaches considered

- **A. Docker on WSL2, a fresh container per build (chosen).** Docker Desktop runs on WSL2, which Windows 11 Home supports. Each build gets a new container with `--gpus all` and one empty output folder. The container is deleted after the build. Cost: the owner installs WSL2 and Docker Desktop once (admin rights, one reboot, about 4 GB of disk).
- **B. A dedicated WSL2 distro, no Docker.** Lighter, with drive automount and Windows interop turned off. Resetting it between builds means re-importing the distro. Network and resource limits per build are harder. Isolation is weaker than A.
- **C. Hybrid.** CPU items stay on GitHub Actions, GPU and agent items run locally. Two build paths to maintain, and the PC still needs A or B.

The owner chose A on 2026-12-01.

## Decisions taken with the owner

- Runner: Docker on WSL2 on the owner's PC.
- Coder: Claude Code inside the container, on the owner's Claude subscription.
- Model split: Haiku plans and implements; Sonnet reviews and fixes what it finds.
- Local LLM for agent demos: a larger model that uses most of the 16 GB GPU. `mimo-v2.6` stays the feed-scoring model.

## Design

### 1. Item selection

The Codex digest replaces the boolean `cpu_demo` with a `hardware` field. Its values:

- `cpu`: the package runs a small example on a CPU.
- `gpu`: a small example needs one NVIDIA GPU with at most 16 GB of memory.
- `llm`: the package calls an LLM; a small example works with a local OpenAI-compatible endpoint.
- `gpu+llm`: both of the above.
- `infeasible`: needs more than 16 GB of GPU memory, a cluster, a paid non-LLM API, private data, or a download larger than about 10 GB.

Codex judges `hardware` from the README and docs, without running anything. The prompt keeps the rule from commit cfbc225: judge from documentation.

An item is eligible when it has a `code_url`, an open license, and `hardware` other than `infeasible`. The first eligible item in rank order wins. The skip reason becomes "no item with public code and an open license that fits this PC".

License check: the SPDX id is normalized before the lookup. A trailing `-only` or `-or-later` is removed, so `GPL-3.0-or-later` matches `GPL-3.0`. The allowed set adds `BSD-2-Clause-Patent`, `0BSD`, `PSF-2.0` and `CC0-1.0`. Content licenses such as `CC-BY-4.0` stay excluded, because they do not cover code.

Older digests carry `cpu_demo` and no `hardware`. For them, `cpu_demo: true` maps to `cpu`, and anything else maps to `infeasible`. Old days therefore behave as before.

### 2. The sandbox

The build image is built on the PC from a Dockerfile in this repo (`src/radar/builds/local/Dockerfile`). Contents:

- base: an NVIDIA CUDA runtime image for Ubuntu 24.04
- Python 3.12, Node 22, and Claude Code at the version pinned in today's workflow
- a non-root user `builder` with no sudo

The panel builds the image and tags it `radar-build:<hash of the Dockerfile>`. A changed Dockerfile therefore triggers a rebuild.

Each build starts one container with these flags:

- `--rm`, so the container is deleted when it stops
- `--gpus all`, but only when `hardware` is `gpu` or `gpu+llm`
- `--memory 24g --cpus 12 --pids-limit 4096`, all three set in Settings
- `--cap-drop ALL --security-opt no-new-privileges`
- one bind mount: a new, empty scratch folder at `/out`. The scratch folder lives under the user app-data folder, never inside the repo or Box.
- `--add-host host.docker.internal:host-gateway`, so demos can reach Ollama on the host
- network access through Docker's default bridge, needed for pip installs and package docs

No other host path is mounted. The container never sees `C:\`, the repo, the browser profiles or Credential Manager.

Known limit: the default bridge lets the container reach any service on the PC's network, including the panel on port 8765. The panel requires its random bearer token for every API call, so a call from the container is refused. Ollama is reachable, which demos need.

### 3. The build phases

The phases match today's workflow, with the model split changed:

1. **Plan** with Haiku (`--max-turns 20`, 10 minutes).
2. **Implement** with Haiku (`--max-turns 60`, 30 minutes).
3. **Review** with Sonnet (`--max-turns 30`, 15 minutes). Sonnet checks the notebook against the build prompt, runs it, and fixes failures.

All three phases run in one container, which holds the Claude token as an environment variable. Each phase writes its log to a file that is never published, the same as today.

4. **Final run** in a second, new container with no token. It installs `requirements.txt` and runs `papermill demo.ipynb demo.ipynb` (600 seconds per cell). The final notebook outputs therefore come from a run that never held the token.

A failed final run is handled as today: the kit is still published, with the notebook's failure shown in it, and the record says "did_not_run". (Builder's call, recorded here: this keeps the current publisher and website behavior.)

The whole build has a 90-minute limit, set in Settings. A build that hits the limit is stopped, and the day's record says "failed".

Phase models, turn limits and phase timeouts are all set in Settings. The defaults are the values above.

### 4. The local LLM for demos

Default model: `gpt-oss:20b` with a 32k context. It is about 14 GB in GPU memory and has native tool calling. The model name and context size are set in Settings. Any model Ollama serves can replace it.

The container gets three environment variables:

- `OPENAI_BASE_URL=http://host.docker.internal:11434/v1`
- `OPENAI_API_KEY=ollama`
- `RADAR_DEMO_MODEL=<model name>`

The build prompt tells the coder to read the endpoint and model from these variables, with those values as defaults. A reader can then point the notebook at their own endpoint.

GPU memory is shared, so the runner manages it:

- `hardware` is `gpu`: before the build, the runner unloads every Ollama model (`keep_alive: 0`), so the demo gets the full 16 GB.
- `hardware` is `llm`: the runner loads the demo model before the build and unloads it afterwards.
- `hardware` is `gpu+llm`: the runner loads a second, smaller model instead (Settings: "demo model for GPU + LLM days", default a 9B-class model of about 6 GB, 16k context). This leaves about 9 GB of GPU memory for the demo. The build prompt states that budget. Codex marks an item `gpu+llm` only when its small example fits in about 9 GB; otherwise the item is `infeasible`. (Builder's call, recorded here: a fixed second model is simpler and more predictable than offloading layers to the CPU.)

The daily run holds its run lock throughout, so feed scoring never runs at the same time as a build.

### 5. The Claude token

The token moves to Windows Credential Manager, through `keyring`, the same store the email password uses. Service name: `research-radar`; entry: `claude-subscription-token`.

The panel's Save token button writes to Credential Manager when the runner is local. The runner reads the token only at container start and passes it with `docker run --env-file`. The env file is a temp file, deleted as soon as the container has started. The token is never written to the scratch folder, a log or a record.

Accepted risk (owner, 2026-12-01): the token sits in the same container as third-party code with network access, so that code could read and send the token. This is the same exposure as today's GitHub build job. The tripwire below only stops the token from being published; it cannot stop the token from being sent out. The limits are that the token reaches only the owner's Claude subscription, and the owner can revoke it at any time in the Claude account. The panel's token card says so.

After the build, the PC runs today's token tripwire over the scratch folder. The tripwire looks for the raw token, its hex form and its base64 forms. A hit wipes the output, and the day's record says "blocked".

### 6. Publishing

The local runner does not commit to main. Instead:

1. The PC leak-scans the output with `scan.py`. The scan uses the personal markers, including `profile.private_markers`. A finding blocks the build, and the record says "blocked".
2. The PC pushes the output to a branch `incoming/<folder>` in daily-builds, using the owner's `gh` login.
3. A new workflow in daily-builds runs on pushes to `incoming/**`. The workflow holds no secrets and gets `contents: write` only. It re-runs `publish_build.py`, which scans again, copies the files into `<folder>/` on main, and commits as `github-actions[bot]` with a UTC date. It then deletes the incoming branch.
4. The PC waits for that workflow run and records "published" with the folder URL, as today.

Main therefore keeps only bot commits. The incoming branch carries the owner's identity for a few minutes, then the workflow deletes it. Because the incoming branch is public while it exists, the leak scan runs before the push, not after it.

### 7. Records and the website

`build.json` keeps its fields. `run_id` holds the publish workflow's run id. A new field, `runner`, is `"local"` or `"actions"`. The website whitelists `status`, `package`, `folder` and `url`, so it needs no change.

### 8. Panel and setup

Settings, Daily builds group:

- runner: `local` or `actions` (default `local`)
- demo model and its context size
- phase models (plan, implement, review) and their turn limits
- container memory, CPU and process limits, and the whole-build time limit

Setup checklist rows, each with a fix button where one is possible:

- WSL2 installed: link to Microsoft's install page; the owner runs it as admin.
- Docker Desktop running: link to the installer.
- GPU visible in containers: runs `nvidia-smi` in the build image.
- Build image present: a "Build image" button.
- Demo model pulled: a "Pull model" button that runs `ollama pull`.
- Claude token stored: opens the token card on the Daily builds tab.

The Daily builds tab shows the live phase of a running build (plan, implement, review, final run, publish).

### 9. Scheduling

Builds stay in the daily run, right after the digest (`builds.mode = with_digest`). The daily run already runs on the PC at 04:00, so nothing new is scheduled. A build failure never fails the daily run.

The email stage runs after the build, as today, so the email can report the build. With the 90-minute limit, the email can therefore arrive up to about 90 minutes later than the digest. (Builder's call, recorded here: this keeps the order the owner chose for the current builds.)

## What is left to the builder

- The exact CUDA base image tag and the pinned versions in the Dockerfile.
- How the runner talks to Docker: the `docker` CLI with argv lists, or the Docker SDK.
- How the phase progress reaches the panel.
- Whether the `actions` runner keeps the old CPU-only gate or uses the new `hardware` gate with GPU and LLM items skipped.

## Review focus

The cases most likely to break for the owner, most likely first:

1. Docker Desktop is not running at 04:00, for example after a reboot before login. Expected: the record says "skipped: Docker is not running", and the digest and email still go out.
2. The demo model is not pulled, or Ollama is down, on an `llm` day. Expected: a skip with a clear reason, before any Claude turn is spent.
3. A GPU demo plus the LLM run out of GPU memory. Expected: the final run fails, the kit is published with the failure shown, and the record says "did_not_run".
4. A build hangs past 90 minutes. Expected: both containers are stopped and removed, and the scratch folder is deleted.
5. The PC sleeps or reboots mid-build. Expected: the next run marks the stale "building" record as "failed" and removes leftover containers labelled `radar-build`.
