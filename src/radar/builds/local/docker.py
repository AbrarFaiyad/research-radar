"""Docker primitives for local sandbox builds.

Every call is an argv list with an allowlisted environment. The container gets one bind mount:
a new, empty scratch folder at /out. Messages raised in LocalError are fixed phrases, never
docker output.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from radar.config import Config

DOCKERFILE = Path(__file__).with_name("Dockerfile")
DOCKER_FALLBACK = "C:/Program Files/Docker/Docker/resources/bin/docker.exe"
DOCKER_DESKTOP = "C:/Program Files/Docker/Docker/Docker Desktop.exe"
START_WAIT_S = 180
START_POLL_S = 5
DOCKER_TIMEOUT_S = 60
BUILD_TIMEOUT_S = 1800
LABEL = "radar-build=1"
ENV_ALLOW = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
)

DockerFn = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


class LocalError(RuntimeError):
    """A local-build step failed; the message is a fixed phrase."""


def docker_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() in ENV_ALLOW}


def docker(args: list[str], timeout: float = DOCKER_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    exe = shutil.which("docker") or DOCKER_FALLBACK
    return subprocess.run(  # noqa: S603 - argv list, no shell
        [exe, *args],
        env=docker_env(),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _fn(run: DockerFn | None) -> DockerFn:
    """The module's docker, looked up when called, so tests can replace it."""
    return run if run is not None else globals()["docker"]


def _ok(run: DockerFn | None, args: list[str], timeout: float = DOCKER_TIMEOUT_S) -> bool:
    try:
        return _fn(run)(args, timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def image_tag() -> str:
    data = DOCKERFILE.read_bytes().replace(b"\r\n", b"\n")
    return "radar-build:" + hashlib.sha256(data).hexdigest()[:12]


def available(run: DockerFn | None = None) -> bool:
    return _ok(run, ["info"])


def _launch_desktop() -> bool:
    """Start Docker Desktop if it is installed here. True when it was started."""
    if not Path(DOCKER_DESKTOP).exists():
        return False
    try:
        subprocess.Popen(  # noqa: S603 - fixed path, no shell
            [DOCKER_DESKTOP],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError:
        return False
    return True


def ensure_running(
    run: DockerFn | None = None,
    launch: Callable[[], bool] = _launch_desktop,
    wait_s: float = START_WAIT_S,
    poll_s: float = START_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """True when the Docker engine answers. If it does not, start Docker Desktop once and
    wait up to wait_s for the engine, so a PC where Docker does not start at login still builds."""
    if available(run):
        return True
    if not launch():
        return False
    waited = 0.0
    while waited < wait_s:
        sleep(poll_s)
        waited += poll_s
        if available(run):
            return True
    return False


def image_present(run: DockerFn | None = None) -> bool:
    return _ok(run, ["image", "inspect", image_tag()])


def build_image(run: DockerFn | None = None) -> None:
    args = ["build", "-t", image_tag(), "-f", str(DOCKERFILE), str(DOCKERFILE.parent)]
    if not _ok(run, args, BUILD_TIMEOUT_S):
        raise LocalError("could not build the image")


def gpu_visible(run: DockerFn | None = None) -> bool:
    return _ok(run, ["run", "--rm", "--gpus", "all", image_tag(), "nvidia-smi", "-L"], 120)


def run_argv(
    cfg: Config,
    *,
    name: str,
    scratch: Path,
    gpu: bool,
    env_file: Path | None,
    extra_env: dict[str, str],
) -> list[str]:
    b = cfg.builds
    argv = [
        "run",
        "--rm",
        "--name",
        name,
        "--label",
        LABEL,
        "--add-host",
        "host.docker.internal:host-gateway",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        str(b.container_pids),
        "--memory",
        f"{b.container_memory_gb}g",
        "--cpus",
        str(b.container_cpus),
        "-v",
        f"{scratch.resolve()}:/out",
    ]
    if gpu:
        argv += ["--gpus", "all"]
    if env_file is not None:
        argv += ["--env-file", str(env_file)]
    for key, value in extra_env.items():
        argv += ["-e", f"{key}={value}"]
    argv.append(image_tag())
    return argv


def prune_old_images(run: DockerFn | None = None) -> int:
    """Remove radar-build images other than the current one. Returns how many were removed."""
    try:
        proc = _fn(run)(
            ["images", "--format", "{{.Repository}}:{{.Tag}}", "radar-build"], DOCKER_TIMEOUT_S
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    if proc.returncode != 0:
        return 0
    current = image_tag()
    removed = 0
    for tag in proc.stdout.split():
        if tag == current or not tag.startswith("radar-build:"):
            continue
        if _ok(run, ["rmi", tag]):
            removed += 1
    return removed


def remove_leftovers(run: DockerFn | None = None) -> int:
    """Remove containers an earlier crashed build left behind. Returns how many."""
    try:
        proc = _fn(run)(["ps", "-aq", "--filter", f"label={LABEL}"], DOCKER_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    ids = proc.stdout.split() if proc.returncode == 0 else []
    if ids:
        _ok(run, ["rm", "-f", *ids])
    return len(ids)
