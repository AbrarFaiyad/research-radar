"""Run one daily build in local Docker containers.

The first container holds the Claude token for three Claude Code passes (plan, implement,
review). A second container, with no token, re-runs the notebook with papermill, so the
published outputs come from a run that never held the token. The token reaches the first
container only through a temp --env-file in a private temp folder, deleted as soon as
`docker run` returns. Reasons are fixed phrases; docker output is never logged or recorded.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from radar.builds import token as token_mod
from radar.builds.local import docker as docker_mod
from radar.builds.local import llm, tripwire
from radar.builds.local.docker import DOCKER_TIMEOUT_S, DockerFn, LocalError, run_argv

if TYPE_CHECKING:
    from radar.config import Config

PHASES_DIR = Path(__file__).resolve().parents[1] / "template" / "tools" / "phases"
PHASES = ("plan", "implement", "review")
FOLDER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_[a-z0-9-]+_[a-z0-9-]+$")
PHASE_CMD = (
    "cat /tmp/phases/prompt.txt /tmp/phases/{phase}.md"
    " | claude -p --model {model} --max-turns {turns} --permission-mode bypassPermissions"
    " > /tmp/{phase}.log 2>&1"
)
# The image has no system pip (and Ubuntu's Python refuses one), so the run uses a venv in /tmp.
FINAL_CMD = (
    "python -m venv /tmp/nb-venv && . /tmp/nb-venv/bin/activate"
    " && pip install papermill ipykernel && pip install -r requirements.txt"
    " && papermill demo.ipynb demo.ipynb -k python3 --cwd . --execution-timeout 600"
)
CACHES = ("__pycache__", ".ipynb_checkpoints", ".venv", ".git")
KILL_GRACE_S = 10  # `timeout -k`: SIGKILL this long after SIGTERM
EXEC_SLACK_S = 30  # the docker CLI waits a little past the in-container timeout

NO_TOKEN = "Claude token not stored"
TIME_LIMIT = "build hit the time limit"
NOT_STARTED = "could not start the build container"
NOT_COPIED = "could not copy the build instructions"
NOT_STOPPED = "could not stop the build container"
NOT_CHECKED = "build output could not be checked"
TRIPWIRE = "token tripwire"
NO_SCRATCH = "could not use the scratch folder"

CPU_RULE = "- Use CPU only. No GPU, no CUDA."
GPU_RULE = (
    "- One NVIDIA GPU with 16 GB of memory is available through CUDA. Use it when it helps,"
    " and keep the demo within that memory."
)
LLM_RULE = (
    "- An OpenAI-compatible LLM endpoint is available. Read its URL from the environment"
    " variable `$OPENAI_BASE_URL` (default `{url}`) and the model name from `$RADAR_DEMO_MODEL`"
    " (default `{model}`); the API key is in `$OPENAI_API_KEY`. Read both from the environment"
    " with those defaults, so a reader can point the notebook at their own endpoint. Never"
    " hard-code another provider."
)
SHARED_GPU_RULE = "- The LLM shares the GPU: the demo may use at most 9 GB of GPU memory."


def hardware_block(hardware: str, cfg: Config) -> str:
    """The hardware rules that fill {{HARDWARE}} in the build prompt."""
    port = urlparse(cfg.llm.host).port or 11434
    url = f"http://host.docker.internal:{port}/v1"
    if hardware == "cpu":
        return CPU_RULE
    if hardware == "gpu":
        return GPU_RULE
    if hardware == "llm":
        return CPU_RULE + "\n" + LLM_RULE.format(url=url, model=llm.DEMO)
    if hardware == "gpu+llm":
        rules = (GPU_RULE, LLM_RULE.format(url=url, model=llm.DEMO_SMALL), SHARED_GPU_RULE)
        return "\n".join(rules)
    raise ValueError("unknown hardware")


def scratch_dir(cfg: Config, folder: str) -> Path:
    """The build's scratch folder, the only host folder a container sees (at /out)."""
    if not FOLDER_RE.fullmatch(folder):
        raise LocalError("bad folder name")
    return cfg.builds_dir / "scratch" / folder


def _call(run: DockerFn, args: list[str], timeout: float) -> int | None:
    """The exit code, or None when docker could not run or timed out. Output is dropped."""
    try:
        return run(args, max(1.0, timeout)).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def _fresh(scratch: Path) -> None:
    if os.path.lexists(scratch):
        tripwire.wipe(scratch)
    (scratch / "work").mkdir(parents=True)


def _real_dir(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink() and not path.is_junction()
    except OSError:
        return False


def _clean_work(work: Path, top: bool = True) -> None:
    """Remove PLAN.md and caches; links are removed or skipped, never followed."""
    if not _real_dir(work):
        return  # the tripwire flags a linked or missing work folder
    with contextlib.suppress(OSError):
        for entry in list(os.scandir(work)):
            path = Path(entry.path)
            if entry.name in CACHES or (top and entry.name == "PLAN.md"):
                tripwire.wipe(path)
            elif _real_dir(path):
                _clean_work(path, top=False)


def _write_status(scratch: Path, ran: bool) -> None:
    path = scratch / "status.json"
    if os.path.lexists(path):
        tripwire.wipe(path)  # a container-made file or link is replaced, never written through
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"ran": ran}) + "\n")


def _start(run, cfg, name, scratch, gpu, env, key, timeout) -> bool:
    """`docker run -d` the token container; the env file exists only while that call runs."""
    tmp = Path(tempfile.mkdtemp(prefix="radar-env-"))  # private: mode 0700, the user's temp
    env_file = tmp / "claude.env"
    try:
        fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"CLAUDE_CODE_OAUTH_TOKEN={key}\n")
        argv = run_argv(cfg, name=name, scratch=scratch, gpu=gpu, env_file=env_file, extra_env=env)
        # the container outlives this process only until its own limit, then --rm removes it
        life = str(cfg.builds.time_limit_min * 60 + 600)
        return _call(run, [argv[0], "-d", *argv[1:], "sleep", life], timeout) == 0
    finally:
        with contextlib.suppress(OSError):
            env_file.unlink(missing_ok=True)
        shutil.rmtree(tmp, ignore_errors=True)


def _copy_phases(run: DockerFn, name: str, prompt: str, timeout: float) -> bool:
    with tempfile.TemporaryDirectory(prefix="radar-phases-") as tmp:
        src = Path(tmp) / "phases"
        src.mkdir()
        (src / "prompt.txt").write_text(prompt, encoding="utf-8", newline="\n")
        for phase in PHASES:
            shutil.copyfile(PHASES_DIR / f"{phase}.md", src / f"{phase}.md")
        return _call(run, ["cp", str(src), f"{name}:/tmp/phases"], timeout) == 0


def run_local(
    cfg: Config,
    folder: str,
    prompt: str,
    hardware: str,
    *,
    run: DockerFn | None = None,
    http: llm.Http | None = None,
    clock: Callable[[], float] = time.monotonic,
    log: Callable = print,
) -> tuple[str, str]:
    """Build in local containers. Returns (status, reason), status ready | failed | blocked.

    On "ready" the scratch folder holds work/ and status.json for publish_build.py --src.
    On "failed" the scratch folder is deleted; on "blocked" it is left empty.
    """
    fn: DockerFn = run if run is not None else (lambda a, t: docker_mod.docker(a, t))
    key = (token_mod.get_token() or "").strip()
    if not key:
        return "failed", NO_TOKEN
    try:
        scratch = scratch_dir(cfg, folder)
    except LocalError as exc:
        return "failed", str(exc)
    b = cfg.builds
    start = clock()

    def left() -> float:
        return b.time_limit_min * 60 - (clock() - start)

    suffix = secrets.token_hex(4)
    claude_name, final_name = f"radar-claude-{suffix}", f"radar-final-{suffix}"
    gpu = hardware in ("gpu", "gpu+llm")

    def build() -> tuple[str, str]:
        _fresh(scratch)
        docker_mod.remove_leftovers(fn)
        env = llm.prepare(cfg, hardware, http)
        if not _start(fn, cfg, claude_name, scratch, gpu, env, key, min(DOCKER_TIMEOUT_S, left())):
            return "failed", NOT_STARTED
        if not _copy_phases(fn, claude_name, prompt, min(DOCKER_TIMEOUT_S, left())):
            return "failed", NOT_COPIED
        for phase in PHASES:
            if left() <= 0:
                return "failed", TIME_LIMIT
            log(f"builds: phase {phase}")
            model = shlex.quote(getattr(b, f"{phase}_model"))
            turns = int(getattr(b, f"{phase}_turns"))
            secs = int(max(1, min(getattr(b, f"{phase}_timeout_min") * 60, left())))
            cmd = PHASE_CMD.format(phase=phase, model=model, turns=turns)
            argv = ["exec", claude_name, "timeout", "-k", str(KILL_GRACE_S), str(secs)]
            _call(fn, [*argv, "sh", "-c", cmd], secs + KILL_GRACE_S + EXEC_SLACK_S)
        if left() <= 0:
            return "failed", TIME_LIMIT
        if _call(fn, ["rm", "-f", claude_name], DOCKER_TIMEOUT_S) != 0:
            return "failed", NOT_STOPPED
        _clean_work(scratch / "work")

        log("builds: phase final run")
        argv = run_argv(
            cfg, name=final_name, scratch=scratch, gpu=gpu, env_file=None, extra_env=env
        )
        rc = _call(fn, [*argv, "sh", "-c", FINAL_CMD], left())
        if left() <= 0:
            return "failed", TIME_LIMIT
        _clean_work(scratch / "work")
        _write_status(scratch, rc == 0)

        why = tripwire.scan_dir(scratch, key)
        if why:
            tripwire.empty(scratch)
            return ("blocked", TRIPWIRE) if why == "key" else ("failed", NOT_CHECKED)
        return "ready", ""

    try:
        status, reason = build()
    except LocalError as exc:
        status, reason = "failed", str(exc)
    except OSError:
        status, reason = "failed", NO_SCRATCH
    except Exception as exc:  # noqa: BLE001 - never surface or log the text, only the class
        log(f"builds: {type(exc).__name__}")
        status, reason = "failed", "local build failed"
    finally:
        for name in (claude_name, final_name):  # gone already on the normal path
            _call(fn, ["rm", "-f", name], DOCKER_TIMEOUT_S)
        try:
            llm.unload_all(cfg, http)
        except Exception:  # noqa: BLE001 - the post-build unload never fails the build
            log("builds: could not unload the demo models")
    if status == "failed" and os.path.lexists(scratch):
        with contextlib.suppress(OSError):
            tripwire.wipe(scratch)
    return status, reason
