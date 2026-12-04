"""Ollama GPU memory and demo models for local sandbox builds.

Requests through Ollama's OpenAI endpoint cannot set num_ctx, so the context is baked into
derived models (radar-demo, radar-demo-small). Messages raised in LocalError are fixed phrases,
never HTTP bodies or subprocess output.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlparse

import httpx

from radar.builds.local.docker import LocalError

if TYPE_CHECKING:
    from radar.config import Config

DEMO = "radar-demo"
DEMO_SMALL = "radar-demo-small"
PULL_TIMEOUT_S = 3600
CREATE_TIMEOUT_S = 300
QUICK_TIMEOUT_S = 15
LOAD_TIMEOUT_S = 300
KEEP_ALIVE = "2h"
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
    "OLLAMA_HOST",
    "OLLAMA_MODELS",
)

RunFn = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


class Http(Protocol):
    def get(self, url: str, timeout: float) -> dict[str, Any]: ...

    def post(self, url: str, payload: dict[str, Any], timeout: float) -> None: ...


class HttpxHttp:
    def get(self, url: str, timeout: float) -> dict[str, Any]:
        r = httpx.get(url, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def post(self, url: str, payload: dict[str, Any], timeout: float) -> None:
        httpx.post(url, json=payload, timeout=timeout).raise_for_status()


def ollama(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    exe = shutil.which("ollama") or "ollama"
    return subprocess.run(  # noqa: S603 - argv list, no shell
        [exe, *args],
        env={k: v for k, v in os.environ.items() if k.upper() in ENV_ALLOW},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _base(cfg: Config) -> str:
    return cfg.llm.host.rstrip("/")


def _get(cfg: Config, http: Http | None, path: str) -> dict[str, Any]:
    try:
        return (http or HttpxHttp()).get(f"{_base(cfg)}{path}", QUICK_TIMEOUT_S)
    except (httpx.HTTPError, OSError, ValueError) as e:
        raise LocalError("Ollama is not running") from e


def _post(cfg: Config, http: Http | None, payload: dict[str, Any], timeout: float) -> None:
    try:
        (http or HttpxHttp()).post(f"{_base(cfg)}/api/generate", payload, timeout)
    except (httpx.HTTPError, OSError, ValueError) as e:
        raise LocalError("Ollama is not running") from e


def _run(cfg_run: RunFn | None, args: list[str], timeout: float) -> bool:
    fn = cfg_run if cfg_run is not None else globals()["ollama"]
    try:
        return fn(args, timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_demo_models(cfg: Config, http: Http | None = None, run: RunFn | None = None) -> None:
    """Pull the base models and create the context-baked derived models."""
    b = cfg.builds
    for base, derived, ctx in (
        (b.demo_model, DEMO, b.demo_ctx),
        (b.demo_model_small, DEMO_SMALL, b.demo_ctx_small),
    ):
        if not _run(run, ["pull", base], PULL_TIMEOUT_S):
            raise LocalError("could not pull the demo models")
        fd, name = tempfile.mkstemp(prefix="radar-modelfile-", suffix=".txt")
        path = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(f"FROM {base}\nPARAMETER num_ctx {ctx}")
            ok = _run(run, ["create", derived, "-f", str(path)], CREATE_TIMEOUT_S)
        finally:
            path.unlink(missing_ok=True)
        if not ok:
            raise LocalError("could not create the demo models")


def _models(cfg: Config, http: Http | None, path: str) -> list[dict[str, Any]]:
    """The model entries of a reply; any other shape means Ollama did not answer as expected."""
    reply = _get(cfg, http, path)
    models = reply.get("models") if isinstance(reply, dict) else None
    if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
        raise LocalError("Ollama is not running")
    return models


def model_present(cfg: Config, name: str, http: Http | None = None) -> bool:
    names = {m.get("name", "") for m in _models(cfg, http, "/api/tags")}
    return name in names or f"{name}:latest" in names


def unload_all(cfg: Config, http: Http | None = None) -> None:
    for m in _models(cfg, http, "/api/ps"):
        if name := m.get("name"):
            _post(cfg, http, {"model": name, "keep_alive": 0}, QUICK_TIMEOUT_S)


def prepare(cfg: Config, hardware: str, http: Http | None = None) -> dict[str, str]:
    """Free GPU memory, load the demo model if the build needs one, return the container env.

    A cpu or gpu build does not need Ollama: if it is down, nothing is loaded and the GPU is free.
    """
    if hardware not in ("llm", "gpu+llm"):
        with contextlib.suppress(LocalError):
            unload_all(cfg, http)
        return {}
    unload_all(cfg, http)
    model = DEMO_SMALL if hardware == "gpu+llm" else DEMO
    _post(cfg, http, {"model": model, "keep_alive": KEEP_ALIVE}, LOAD_TIMEOUT_S)
    port = urlparse(cfg.llm.host).port or 11434
    return {
        "OPENAI_BASE_URL": f"http://host.docker.internal:{port}/v1",
        "OPENAI_API_KEY": "ollama",
        "RADAR_DEMO_MODEL": model,
    }
