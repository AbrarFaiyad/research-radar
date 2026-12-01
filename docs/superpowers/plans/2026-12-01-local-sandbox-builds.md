# Local Sandbox Builds Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run the daily build on the owner's PC in a throwaway Docker container with the RTX 5080 and a local Ollama model, and pick items by a `hardware` field instead of the CPU-only gate.

**Architecture:** Selection reads a new `hardware` field from the Codex digest. A local runner starts one container for the three Claude passes (Haiku plan, Haiku implement, Sonnet review) and a second, tokenless container for the final papermill run. The PC leak-scans the output and pushes it to an `incoming/<folder>` branch. A secret-free workflow in daily-builds republishes it to main as `github-actions[bot]`.

**Tech Stack:** Python 3.12, Docker Desktop on WSL2 (`docker` CLI, argv lists), Ollama HTTP API, `keyring`, `gh`, GitHub Actions, FastAPI panel.

**Spec:** `docs/superpowers/specs/2026-12-01-local-sandbox-builds-design.md`

## Global Constraints

- Every subprocess call uses an argv list, never a shell string, with an allowlisted environment (see `run.GIT_ENV_ALLOW`, `actions.ENV_ALLOW`).
- The container gets exactly one bind mount: a new, empty scratch folder at `/out`, under `cfg.builds_dir / "scratch" / <folder>`. Never the repo, Box, `config/`, `data/`, or any browser profile.
- Container flags: `--rm`, `--label radar-build=1`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--memory {container_memory_gb}g`, `--cpus {container_cpus}`, `--pids-limit {container_pids}`, `--add-host host.docker.internal:host-gateway`. `--gpus all` only when `hardware` is `gpu` or `gpu+llm`.
- The token comes only from Credential Manager (service `research-radar`, username `claude-subscription-token`). It reaches the container only through a temp `--env-file`, deleted right after `docker run` returns. It never goes into argv, a log, a record, or the scratch folder.
- Record reasons are fixed phrases, never subprocess output, paths, or file contents.
- Every new config key gets a `settings.SCHEMA` entry (`tests/test_settings_coverage.py` fails otherwise).
- Tests never run real `docker`, `gh`, `git` against remotes, Ollama, or keyring: inject fakes. Add an autouse `_no_real_docker` guard to `tests/conftest.py` like `_no_real_gh`.
- `build.json` keeps its fields; add `runner` (`"local"` | `"actions"`). Main-branch commits in daily-builds are only by `github-actions[bot]`.
- Defaults: runner `local`; demo model `gpt-oss:20b`, context 32768; small demo model `qwen3.5:9b`, context 16384; models plan `haiku`, implement `haiku`, review `sonnet`; turns 20/60/30; phase timeouts 10/30/15 min; memory 24 GB; CPUs 12; pids 4096; whole-build limit 90 min. Verify the `qwen3.5:9b` tag exists on ollama.com before committing it; if not, use the nearest 8–9B tool-calling tag and note it in the ledger.

## Review Focus

1. Docker Desktop not running at 04:00 (reboot before login). Expected: record `skipped`, reason "Docker is not running"; digest and email still go out. Test in Task 7.
2. Demo model missing or Ollama down on an `llm` day. Expected: `skipped` before any Claude turn, reason "demo model not available". Test in Task 7.
3. GPU demo plus LLM out of GPU memory. Expected: final run fails, kit published with the failure shown, record `did_not_run`. Test in Task 5.
4. Build passes 90 minutes. Expected: both containers stopped and removed, scratch folder deleted, record `failed`, reason "build hit the time limit". Test in Task 5.
5. PC slept or rebooted mid-build. Expected: next run marks the stale local `building` record `failed` (reason "build was interrupted") and removes containers labelled `radar-build=1`. Test in Task 7.

---

### Task 1: Hardware-based item selection

**Files:**
- Modify: `src/radar/digest.py` (CODEX_SCHEMA item properties and `required`)
- Modify: `prompts/codex_digest.md` (replace the `cpu_demo` line)
- Modify: `src/radar/builds/select.py`
- Test: `tests/test_builds_select.py`, `tests/test_digest_podcast.py`

**Interfaces:**
- Produces: `HARDWARE = ("cpu", "gpu", "llm", "gpu+llm", "infeasible")`; `item_hardware(item: dict) -> str`; `normalize_license(spdx: str) -> str`; `pick(result, built, allowed: frozenset[str] = HARDWARE_LOCAL) -> tuple[Candidate | None, str]` where `HARDWARE_LOCAL = frozenset({"cpu","gpu","llm","gpu+llm"})` and `HARDWARE_CPU = frozenset({"cpu"})`; `Candidate` gains `hardware: str`. `PUBLIC_KEYS` gains `"hardware"`.
- `NO_ITEM = "no item with public code and an open license that fits this PC"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_gpu_item_is_picked(): # item(code, "MIT", hardware="gpu") ranked 1 -> cand.hardware == "gpu"
def test_infeasible_is_skipped(): # only item hardware="infeasible" -> (None, NO_ITEM)
def test_or_later_and_only_licenses_match():
    assert normalize_license("GPL-3.0-or-later") == "GPL-3.0"
    assert normalize_license("LGPL-2.1-only") == "LGPL-2.1"
def test_new_licenses_allowed(): # each of BSD-2-Clause-Patent, 0BSD, PSF-2.0, CC0-1.0 eligible
def test_content_license_rejected(): # "CC-BY-4.0" -> not eligible
def test_old_cpu_demo_maps(): 
    assert item_hardware({"cpu_demo": True}) == "cpu"
    assert item_hardware({"cpu_demo": False}) == "infeasible"
    assert item_hardware({}) == "infeasible"
    assert item_hardware({"hardware": "warp"}) == "infeasible"
def test_cpu_only_allowed_set(): # pick(result, set(), HARDWARE_CPU) skips a gpu item, takes the next cpu item
def test_hardware_is_public(): # cand.item["hardware"] present; "cpu_demo" not required
```

In `tests/test_digest_podcast.py`: change `test_schema_has_build_fields` to require `hardware` with `enum == list(HARDWARE)` and no `cpu_demo`; change `test_cpu_demo_is_judged_from_docs_not_a_run` to find the `hardware:` line and assert `"do not need to run" in line` and every value of `HARDWARE` appears in the prompt.

- [ ] **Step 2: Run them, expect FAIL** — `pytest tests/test_builds_select.py tests/test_digest_podcast.py -q`

- [ ] **Step 3: Implement**

`normalize_license`: strip, then remove a trailing `-only` or `-or-later`. `OSI_LICENSES` adds the four ids above. `_eligible(item, allowed)`: code_url non-empty, `normalize_license(license) in OSI_LICENSES`, `item_hardware(item) in allowed`. The prompt line, verbatim:

```
  - hardware: judge from the repository's README and documentation; you do not need to run anything. "cpu" if a small example runs on a CPU; "gpu" if a small example needs one NVIDIA GPU with at most 16 GB of memory; "llm" if the package calls an LLM and a small example works with a local OpenAI-compatible endpoint; "gpu+llm" if it needs both and the GPU part fits in about 9 GB; "infeasible" if it needs more GPU memory, a cluster, a paid non-LLM API, private data, or a download larger than about 10 GB.
```

- [ ] **Step 4: Run them, expect PASS**; then `pytest -q` and `ruff check .`
- [ ] **Step 5: Commit** — `Builds: pick by hardware field; normalize SPDX license ids`

---

### Task 2: Config, settings and the token store

**Files:**
- Modify: `src/radar/config.py` (`BuildsCfg`)
- Modify: `src/radar/settings.py` (SCHEMA, Daily builds group)
- Create: `src/radar/builds/token.py`
- Modify: `src/radar/ui/app.py` (`/api/builds/key`)
- Test: `tests/test_builds_config.py`, `tests/test_settings_coverage.py` (unchanged, must pass), `tests/test_ui.py`

**Interfaces:**
- Produces `BuildsCfg` fields: `runner: str = "local"`, `demo_model: str = "gpt-oss:20b"`, `demo_ctx: int = 32768`, `demo_model_small: str = "qwen3.5:9b"`, `demo_ctx_small: int = 16384`, `plan_model: str = "haiku"`, `implement_model: str = "haiku"`, `review_model: str = "sonnet"`, `plan_turns: int = 20`, `implement_turns: int = 60`, `review_turns: int = 30`, `container_memory_gb: int = 24`, `container_cpus: int = 12`, `container_pids: int = 4096`, `time_limit_min: int = 90`.
- Produces `token.get_token() -> str | None`, `token.set_token(value: str) -> None`, `token.SERVICE = "research-radar"`, `token.USERNAME = "claude-subscription-token"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_builds_defaults(): # BuildsCfg() has every default listed above
def test_runner_choice_validated(): # settings.validate({"builds.runner": "cloud"}, cur) -> error on builds.runner
def test_ranges(): # container_memory_gb 4..28, container_cpus 1..16, time_limit_min 15..240, turns 1..200, demo_ctx 2048..131072
def test_token_roundtrip(monkeypatch): # fake keyring module; set_token("x"*40); get_token() == "x"*40; service/username as above
def test_key_endpoint_local_runner_uses_keyring(client, monkeypatch): # runner local -> token.set_token called, repo_init.set_secret not called
def test_key_endpoint_actions_runner_uses_secret(client, monkeypatch): # runner actions -> set_secret called
def test_key_endpoint_never_echoes_token(client, monkeypatch): # response text has no part of the token
```

- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement.** Settings labels in plain words (e.g. "Where builds run", "Local model for agent demos", "Smaller model for GPU + LLM days", "Container memory (GB)"). Phase models, turns, limits and contexts go under Advanced. `runner` is a `choice` with `("local", "actions")`.
- [ ] **Step 4: Run, expect PASS**; full suite and ruff
- [ ] **Step 5: Commit** — `Builds: local runner settings and Credential Manager token store`

---

### Task 3: Docker primitives and the build image

**Files:**
- Create: `src/radar/builds/local/__init__.py`, `src/radar/builds/local/Dockerfile`, `src/radar/builds/local/docker.py`
- Modify: `tests/conftest.py` (autouse `_no_real_docker`)
- Test: `tests/test_local_docker.py`

**Interfaces:**
- Produces `DockerFn = Callable[[list[str], float], subprocess.CompletedProcess[str]]` (argv after `docker`, timeout seconds); `docker(args, timeout) ` real implementation (allowlisted env, `docker` from PATH or `C:/Program Files/Docker/Docker/resources/bin/docker.exe`); `image_tag() -> str` (`"radar-build:" + sha256(Dockerfile bytes)[:12]`); `available(run=None) -> bool` (`docker info` exit 0); `image_present(run=None) -> bool`; `build_image(run=None) -> None` (raises `LocalError`); `gpu_visible(run=None) -> bool` (`run --rm --gpus all <tag> nvidia-smi -L` exit 0); `run_argv(cfg, *, name: str, scratch: Path, gpu: bool, env_file: Path | None, extra_env: dict[str,str]) -> list[str]`; `remove_leftovers(run=None) -> int` (removes containers with label `radar-build=1`); `class LocalError(RuntimeError)` with fixed-phrase messages.

- [ ] **Step 1: Write the failing tests**

```python
def test_run_argv_flags(cfg, tmp_path):
    a = run_argv(cfg, name="b1", scratch=tmp_path, gpu=False, env_file=None, extra_env={})
    for flag in ("--rm", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                 "--label", "radar-build=1", "--pids-limit", "4096", "--memory", "24g", "--cpus", "12"):
        assert flag in a
    assert "--gpus" not in a
    mounts = [a[i + 1] for i, x in enumerate(a) if x in ("-v", "--volume", "--mount")]
    assert mounts == [f"{tmp_path.resolve()}:/out"]
def test_run_argv_gpu(cfg, tmp_path): # gpu=True -> ["--gpus", "all"] adjacent
def test_run_argv_env_file_not_values(cfg, tmp_path): # env_file given -> "--env-file" in a; no element contains "TOKEN="
def test_extra_env_passed_as_e(cfg, tmp_path): # {"RADAR_DEMO_MODEL": "radar-demo"} -> "-e", "RADAR_DEMO_MODEL=radar-demo"
def test_image_tag_changes_with_dockerfile(tmp_path, monkeypatch)
def test_available_false_when_docker_fails() # fake run returns rc 1 -> False
def test_remove_leftovers_filters_label() # fake run sees ["ps","-aq","--filter","label=radar-build=1"] then ["rm","-f",...]
def test_guard_blocks_real_docker() # calling docker.docker(...) under the autouse guard raises AssertionError
```

- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement.** Dockerfile: `FROM nvidia/cuda:<12.x runtime tag>-ubuntu24.04`; install Python 3.12, venv, Node 22, `npm install -g @anthropic-ai/claude-code@<version pinned in template/build.yml>`; `useradd -m builder`; no sudo; `USER builder`; `WORKDIR /out/work`. Pin every version.
- [ ] **Step 4: Run, expect PASS**; full suite and ruff
- [ ] **Step 5: Commit** — `Builds: Docker primitives and the local build image`

---

### Task 4: Ollama GPU manager and demo models

**Files:**
- Create: `src/radar/builds/local/llm.py`
- Test: `tests/test_local_llm.py`

**Interfaces:**
- Produces `DEMO = "radar-demo"`, `DEMO_SMALL = "radar-demo-small"`; `ensure_demo_models(cfg, http=None, run=None) -> None` (pulls `demo_model` and `demo_model_small` with `ollama pull`, then `ollama create radar-demo` / `radar-demo-small` from a temp Modelfile `FROM <model>\nPARAMETER num_ctx <ctx>`); `model_present(cfg, name, http=None) -> bool` (GET `/api/tags`); `unload_all(cfg, http=None) -> None` (GET `/api/ps`, then POST `/api/generate` `{"model": m, "keep_alive": 0}` for each); `prepare(cfg, hardware, http=None) -> dict[str, str]` returning the container env and loading the right model.

Why derived models: requests through Ollama's OpenAI endpoint cannot set `num_ctx`, so the context is baked into `radar-demo`.

- [ ] **Step 1: Write the failing tests**

```python
def test_prepare_gpu_unloads_and_returns_no_llm_env() # hardware "gpu": unload POSTs for every model in /api/ps; env has no OPENAI_BASE_URL
def test_prepare_llm_loads_demo() # "llm": unload, then POST generate {"model": "radar-demo", "keep_alive": "2h"}; env == {"OPENAI_BASE_URL": "http://host.docker.internal:11434/v1", "OPENAI_API_KEY": "ollama", "RADAR_DEMO_MODEL": "radar-demo"}
def test_prepare_gpu_llm_uses_small() # "gpu+llm": RADAR_DEMO_MODEL == "radar-demo-small"
def test_prepare_cpu_unloads() # "cpu": unload, empty env
def test_modelfile_bakes_context(tmp_path) # ensure_demo_models writes "FROM gpt-oss:20b\nPARAMETER num_ctx 32768"
def test_model_present_reads_tags() # /api/tags lists "radar-demo:latest" -> True for "radar-demo"
```

- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement** with `httpx` against `cfg.llm.host`.
- [ ] **Step 4: Run, expect PASS**; full suite and ruff
- [ ] **Step 5: Commit** — `Builds: manage GPU memory and demo models in Ollama`

---

### Task 5: Local build runner (phases, final run, tripwire)

**Files:**
- Create: `src/radar/builds/local/runner.py`, `src/radar/builds/local/tripwire.py`
- Modify: `prompts/build_task.md` (hardware block placeholder `{{HARDWARE}}`)
- Modify: `src/radar/builds/run.py` (`TEMPLATE_RE` and `render_prompt` gain `HARDWARE`)
- Test: `tests/test_local_runner.py`, `tests/test_local_tripwire.py`, `tests/test_builds_run.py`

**Interfaces:**
- Consumes: Task 3 (`run_argv`, `DockerFn`, `image_tag`), Task 4 (`prepare`, `unload_all`), Task 2 (`token.get_token`, cfg fields).
- Produces `run_local(cfg, folder: str, prompt: str, hardware: str, *, run: DockerFn | None = None, http=None, clock=time.monotonic, log=print) -> tuple[str, str]` returning `(status, reason)` with status in `("ready", "failed", "blocked")`; on `"ready"` the scratch folder holds `work/` and `status.json` (`{"ran": bool}`) in the layout `publish_build.py --src` reads. `tripwire.scan_dir(out: Path, token: str) -> str | None` (`None`, `"key"`, `"unscannable"`), ported unchanged in behavior from the tripwire step in `template/build.yml`. `scratch_dir(cfg, folder) -> Path`.
- `hardware_block(hardware: str, cfg) -> str` fills `{{HARDWARE}}`. Text per value: `cpu` keeps "Use CPU only. No GPU, no CUDA."; `gpu` says one NVIDIA GPU with 16 GB is available through CUDA; `llm` says an OpenAI-compatible endpoint is at `$OPENAI_BASE_URL` with model `$RADAR_DEMO_MODEL`, read both from the environment with those defaults, never hard-code another provider; `gpu+llm` says both and that the demo may use at most 9 GB of GPU memory.

Flow (each docker call has a timeout; `clock` drives the whole-build limit):
1. Fresh `scratch_dir`, `remove_leftovers`, `prepare(cfg, hardware)`.
2. Write the token to a temp env file (`CLAUDE_CODE_OAUTH_TOKEN=...`); `docker run -d ... <tag> sleep infinity` with `run_argv(..., env_file=...)`; delete the env file in `finally`.
3. `docker cp` the prompt and `template/tools/phases/{plan,implement,review}.md` into `/tmp/phases/`.
4. Three `docker exec` passes: `sh -c 'cat /tmp/phases/prompt.txt /tmp/phases/<phase>.md | claude -p --model <model> --max-turns <n> --permission-mode bypassPermissions > /tmp/<phase>.log 2>&1'` with the phase timeout. A failed pass never stops the next one.
5. `docker rm -f` the first container. Remove `PLAN.md`, `__pycache__`, `.ipynb_checkpoints`, `.venv`, `.git` from `work/`.
6. Second container, no env file, `gpu` per hardware, same llm env: `pip install papermill ipykernel && pip install -r requirements.txt && papermill demo.ipynb demo.ipynb -k python3 --cwd . --execution-timeout 600`. Write `status.json` `{"ran": <exit 0>}`.
7. `tripwire.scan_dir(scratch, token)`; a hit wipes the scratch folder and returns `("blocked", "token tripwire")`.
8. `unload_all` in `finally`.

- [ ] **Step 1: Write the failing tests** (fake `run` records argv; fake `http`; fake clock)

```python
def test_phases_use_configured_models_and_turns() # exec argv contain "--model haiku --max-turns 20", "haiku ... 60", "sonnet ... 30"
def test_token_never_in_argv(monkeypatch) # token.get_token -> "sk-ant-oat-" + "z"*40; no recorded argv element contains it
def test_env_file_deleted_even_on_failure() # docker run raises -> env file path no longer exists
def test_final_run_has_no_env_file() # second "run" argv has no "--env-file"
def test_final_run_failure_is_ready_not_failed() # papermill exit 1 -> ("ready", ""), status.json {"ran": false}   [Review Focus 3]
def test_time_limit_stops_and_cleans() # clock passes 90 min after implement -> both containers rm -f, scratch deleted, ("failed", "build hit the time limit")   [Review Focus 4]
def test_tripwire_hit_blocks(tmp_path) # token text written into work/x.txt -> ("blocked", "token tripwire"), scratch emptied
def test_tripwire_forms() # scan_dir finds raw, hex, base64 and base64url forms; symlink -> "unscannable"
def test_hardware_block_values() # each hardware value renders its text; "cpu" contains "Use CPU only"
def test_render_prompt_fills_hardware() # template with {{HARDWARE}} -> filled; text inside ITEM_JSON is not treated as a placeholder
```

- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run, expect PASS**; full suite and ruff
- [ ] **Step 5: Commit** — `Builds: run the three passes and the final notebook run in local containers`

---

### Task 6: Publish through an incoming branch

**Files:**
- Create: `src/radar/builds/template/incoming.yml`
- Create: `src/radar/builds/local/publish.py`
- Modify: `src/radar/builds/repo_init.py` (`MANAGED` adds `.github/workflows/incoming.yml`)
- Test: `tests/test_local_publish.py`, `tests/test_builds_template.py`, `tests/test_builds_repo_init.py`

**Interfaces:**
- Consumes: `scan.scan_bytes`, `scan.personal_markers`, `repo_init.run_git` and its allowlisted env and credential helper, `actions.gh`, `actions.url`.
- Produces `leak_free(cfg, scratch: Path) -> bool` (every file under `scratch/work` and `status.json` passes the scan; any blocking finding -> False); `push_incoming(cfg, folder: str, scratch: Path, git=None) -> None` (temp clone, orphan branch `incoming/<folder>`, files under `incoming/` at the branch root, commit with the owner's configured noreply identity, push; raises `ActionsError` with fixed phrases); `wait_publish(cfg, folder: str, since, gh=None) -> tuple[int | None, str, str]` returning `(run_id, status, reason)` with status in `("published", "did_not_run", "blocked", "failed")`.

`incoming.yml` (pin actions to the same SHAs as `build.yml`):
- `on: push: branches: ["incoming/**"]`; `permissions: {}`; job permissions `contents: write`; no secrets.
- Validate the branch name `incoming/<folder>` with the folder regex from `build.yml`.
- Check out the branch to `$RUNNER_TEMP/in`, check out main to the workspace.
- `python tools/publish_build.py --folder "$FOLDER" --src "$RUNNER_TEMP/in/incoming"`, keeping the rc handling and step names of the publish job in `build.yml`.
- `git push` main, then `git push origin --delete "incoming/$FOLDER"` with `if: always()`.

- [ ] **Step 1: Write the failing tests**

```python
def test_incoming_workflow_has_no_secrets() # yaml text has no "secrets."; permissions {} at top; job contents: write only
def test_incoming_workflow_deletes_branch_always()
def test_incoming_workflow_validates_folder()
def test_incoming_is_managed() # ".github/workflows/incoming.yml" in [p for p, _ in repo_init.MANAGED]
def test_leak_free_blocks_personal_marker(cfg, tmp_path) # a file containing a personal marker -> False
def test_push_incoming_branch_and_identity(cfg, tmp_path) # fake git sees "checkout --orphan incoming/<folder>", commit env/user = cfg.builds.git_name/git_email, push to that branch only
def test_push_incoming_errors_are_fixed_phrases() # git failure with stderr containing a path -> ActionsError message has no path
def test_wait_publish_maps_outcomes() # fake gh run list/view: success -> published; scan step failed -> blocked
```

- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run, expect PASS**; full suite and ruff
- [ ] **Step 5: Commit** — `Builds: publish local builds through an incoming branch`

---

### Task 7: Wire the local runner into the daily build

**Files:**
- Modify: `src/radar/builds/run.py`
- Modify: `src/radar/mailer.py` (`_build_line` for local `building`)
- Test: `tests/test_builds_run.py`, `tests/test_builds_cli.py`

**Interfaces:**
- Consumes: Tasks 1–6.
- `BuildRecord` gains `runner: str = "actions"`. `run_build(..., local=None)` takes an injectable object exposing `available`, `image_present`, `model_present`, `get_token`, `run_local`, `leak_free`, `push_incoming`, `wait_publish`, `remove_leftovers` (default: the real modules).

Local path in `run_build`, after the prompt checks:
1. `cfg.builds.runner == "actions"`: today's path, with `pick(result, built, HARDWARE_CPU)`.
2. `"local"`: `pick(result, built, HARDWARE_LOCAL)`. Preflight skips, in order, before any Claude turn: "Docker is not running", "build image missing", "Claude token not stored", "demo model not available" (only for `llm` and `gpu+llm`, checking `radar-demo` or `radar-demo-small`).
3. Write a `building` record with `runner="local"`, `run_id=None`.
4. `run_local`; `"failed"`/`"blocked"` -> that record. `"ready"` -> `leak_free` (False -> `blocked`, "leak scan blocked the build") -> `push_incoming` -> `wait_publish` -> record with `run_id`, `url` and status. Delete the scratch folder at the end in every case.
5. Stale record: at the start of every local run, a record for an earlier day with `status == "building"`, `runner == "local"` becomes `failed`, reason "build was interrupted", and `remove_leftovers` runs.

- [ ] **Step 1: Write the failing tests**

```python
def test_docker_down_skips_before_claude(cfg, ...) # available False -> skipped "Docker is not running"; run_local never called   [Review Focus 1]
def test_llm_day_without_model_skips(cfg, ...) # hardware llm, model_present False -> skipped "demo model not available"; run_local never called   [Review Focus 2]
def test_gpu_day_does_not_need_model(cfg, ...) # hardware gpu, model_present False -> run_local called
def test_local_publish_records_runner_and_url(cfg, ...) # ready + leak_free + published -> build.json status published, runner "local", url actions.url(cfg, folder)
def test_leak_scan_blocks_before_push(cfg, ...) # leak_free False -> push_incoming never called; blocked
def test_stale_local_building_marked_interrupted(cfg, ...)   [Review Focus 5]
def test_actions_runner_keeps_cpu_gate(cfg, ...) # runner actions, only a gpu item -> skipped NO_ITEM
def test_daily_run_continues_when_build_skips(cfg, ...) # docker down -> email stage still runs (tests/test_builds_cli.py)
def test_mail_line_local_building() # build.json building, runner local -> "Daily build still running", no actions link
```

- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run, expect PASS**; full suite and ruff
- [ ] **Step 5: Commit** — `Builds: run daily builds locally in the sandbox`

---

### Task 8: Panel and setup checks

**Files:**
- Modify: `src/radar/doctor.py` (`Probes`, `_builds_checks`)
- Modify: `src/radar/ui/jobs.py`, `src/radar/ui/app.py` (jobs `build-image`, `pull-demo-models`)
- Modify: `src/radar/ui/static/index.html` (fix labels, token card text per runner, phase line on the Daily builds tab)
- Modify: `src/radar/cli.py` (`radar build --image`, `radar build --pull-models`)
- Modify: `README.md` (Daily builds section: local runner setup in five steps)
- Test: `tests/test_doctor.py`, `tests/test_ui.py`, `tests/test_builds_cli.py`

**Interfaces:**
- Consumes: Task 3 (`available`, `image_present`, `gpu_visible`, `build_image`), Task 4 (`ensure_demo_models`, `model_present`), Task 2 (`token.get_token`).
- Local checks (runner `local`) replace the repo-secret check with these rows: "WSL2 installed" (action: `https://learn.microsoft.com/windows/wsl/install`), "Docker Desktop running" (action: `https://www.docker.com/products/docker-desktop/`), "GPU visible in containers" (no action; detail says to update the NVIDIA driver), "Build image" (action `build-image`), "Demo models" (action `pull-demo-models`), "Claude token stored" (action `builds-key`). The "daily-builds repo" and "workflow installed" rows stay.
- The running build's phase is shown on the Daily builds tab, read from the job's last log line that starts with `builds: phase ` (the runner logs `builds: phase plan|implement|review|final run|publish`).

- [ ] **Step 1: Write the failing tests**

```python
def test_local_checks_rows(cfg) # runner local, fake probes -> row names exactly as above, in that order after the repo rows
def test_actions_runner_keeps_secret_row(cfg)
def test_fix_labels_present() # index.html FIX_LABEL has "build-image": "Build image", "pull-demo-models": "Pull models"
def test_jobs_exist(client) # POST /api/jobs {"action": "build-image"} and "pull-demo-models" accepted (fake runner)
def test_token_card_mentions_credential_manager() # index.html token card text contains "Windows Credential Manager"
def test_token_card_states_the_risk() # card text says build code shares the container with the token and that the owner can revoke it in the Claude account
def test_phase_line_rendered() # index.html has element id "b-phase" and JS reading "builds: phase "
```

- [ ] **Step 2: Run, expect FAIL**
- [ ] **Step 3: Implement.** Check the panel in the browser: Setup checklist rows and buttons, Settings → Daily builds rows, token card on the Daily builds tab.
- [ ] **Step 4: Run, expect PASS**; full suite and ruff
- [ ] **Step 5: Commit** — `Builds: panel setup for local sandbox builds`

---

## After all tasks (owner steps, not agent steps)

1. Install WSL2 (`wsl --install`, admin, reboot) and Docker Desktop.
2. In the panel: Build image, Pull models, Save token (Daily builds tab), Set up repo (writes `incoming.yml`).
3. Unpause builds. The agent runs one live build with `radar build --retry` on the latest digest and checks the published folder and the website post.
