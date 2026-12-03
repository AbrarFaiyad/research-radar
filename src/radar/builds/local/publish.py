"""Publish a local sandbox build through a short-lived incoming branch.

The PC leak-scans the kit, pushes it as an orphan `incoming/<folder>` branch with the owner's
noreply identity, and the secret-free workflow incoming.yml in the daily-builds repo republishes
it to main as github-actions[bot] and deletes the branch. The PC never touches main and never
force-pushes. Messages raised in ActionsError and returned as reasons are fixed phrases: never
git or gh output, paths, or file contents.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from radar.builds import actions, repo_init, scan
from radar.builds.actions import ActionsError

if TYPE_CHECKING:
    from radar.config import Config

WORKFLOW = "incoming.yml"
FOLDER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_[a-z0-9-]+_[a-z0-9-]+$")  # as in build.yml
BRANCH_PREFIX = "incoming/"
KIT_DIR = "incoming"
PUBLISH_LIMIT_S = 20 * 60
APPEAR_ATTEMPTS = 20
APPEAR_WAIT_S = 6
STATUS_MAX = 4096
STATUSES = ("published", "did_not_run", "blocked", "failed")
TIMED_OUT = "publish timed out"

_publisher_module: Any = None


def _publisher() -> Any:
    """The workflow's own publisher, loaded so the PC applies exactly the checks main will."""
    global _publisher_module
    if _publisher_module is None:
        src = repo_init.TEMPLATE / "publish_build.py"
        spec = importlib.util.spec_from_file_location("_radar_publish_build", src)
        if spec is None or spec.loader is None:
            raise ImportError("publisher")
        mod = importlib.util.module_from_spec(spec)
        saved_path = list(sys.path)
        saved_scan = sys.modules.get("scan")
        sys.modules["scan"] = scan  # the publisher does `import scan` (vendored beside it)
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path[:] = saved_path
            if saved_scan is None:
                sys.modules.pop("scan", None)
            else:
                sys.modules["scan"] = saved_scan
        _publisher_module = mod
    return _publisher_module


@dataclass(frozen=True)
class Kit:
    """The cleaned, scanned bytes of a build, keyed by path under incoming/ (work/..., status.json).

    These exact bytes were scanned and are the ones pushed: nothing is read again from disk.
    """

    files: dict[str, bytes]


def prepare_kit(cfg: Config, scratch: Path) -> Kit | None:
    """Read, clean (as publish_build.py does) and scan the kit once; None on any finding.

    Every finding blocks, high-entropy ones included, as in the workflow. Anything that cannot
    be checked counts as a leak. The did-not-run banner is left to publish_build.py, which adds
    it from status.json, so the cleaning pass runs as if the notebook had run.
    """
    try:
        pb = _publisher()
        scratch = Path(scratch)
        _ran, blocked, _why = pb.read_status(scratch)
        if blocked:
            return None
        markers = scan.personal_markers(cfg)
        status = scratch / "status.json"
        if status.is_symlink() or not status.is_file() or status.stat().st_size > STATUS_MAX:
            return None
        status_bytes = status.read_bytes()
        if scan.scan_bytes("status.json", status_bytes, markers):
            return None
        files = pb.walk_artifact(scratch / "work")
        if not files:
            return None
        out: dict[str, bytes] = {}
        with tempfile.TemporaryDirectory(prefix="radar-scan-") as tmp:
            stage_dir = Path(tmp) / "stage"
            stage_dir.mkdir()
            real = pb.stage(files, True, stage_dir)
            if any(len(data) > pb.MAX_FILE_MB * scan.MB for data in real.values()):
                return None
            if scan.scan_tree(stage_dir, markers, pb.MAX_FILE_MB, pb.MAX_FOLDER_MB):
                return None
            for rel, _ in files:
                out[f"work/{rel}"] = real[rel] if rel in real else (stage_dir / rel).read_bytes()
        out["status.json"] = status_bytes
    except Exception:  # noqa: BLE001 - unsure means blocked
        return None
    return Kit(out)


def leak_free(cfg: Config, scratch: Path) -> bool:
    return prepare_kit(cfg, scratch) is not None


def _branch_active(cfg: Config, folder: str, gh: actions.GhFn) -> bool:
    """True when an incoming.yml run on this branch is queued or running, or cannot be told."""
    args = [
        "run",
        "list",
        "-R",
        cfg.builds.repo,
        "--workflow",
        WORKFLOW,
        "--branch",
        f"{BRANCH_PREFIX}{folder}",
        "--json",
        "databaseId,status",
        "--limit",
        "20",
    ]
    data = actions._json(gh, args)
    if not isinstance(data, list):
        return True
    return any(not isinstance(x, dict) or x.get("status") != "completed" for x in data)


def push_incoming(
    cfg: Config,
    folder: str,
    kit: Kit,
    git: repo_init.GitFn = repo_init.run_git,
    remote_url: str | None = None,
    gh: actions.GhFn | None = None,
) -> None:
    """Push the kit to a new orphan branch incoming/<folder>; nothing else is ever pushed.

    A leftover branch with no active run (a queued run dropped by the concurrency group) is
    deleted first; one with an active run is left alone and refused.
    """
    if not FOLDER_RE.fullmatch(folder):
        raise ActionsError("invalid build folder name")
    repo_init._check_identity(cfg)
    branch = f"{BRANCH_PREFIX}{folder}"
    url = remote_url or f"https://github.com/{cfg.builds.repo}.git"
    if not any(name.startswith("work/") for name in kit.files):
        raise ActionsError("the build has no files")

    with tempfile.TemporaryDirectory(prefix="radar-git-") as td:
        tmp = Path(td)
        env = repo_init._env(tmp)
        clone = tmp / "repo"
        clone.mkdir()
        prefix = repo_init._prefix(cfg, clone)

        def run(args: list[str], cwd: Path = clone, extra: dict[str, str] | None = None):
            try:
                return git([*prefix, *args], cwd, {**env, **(extra or {})})
            except (OSError, subprocess.TimeoutExpired):
                return None

        def g(args: list[str], fail: str = "git command failed", **kw: Any) -> bytes:
            proc = run(args, **kw)
            if proc is None or proc.returncode != 0:
                raise ActionsError(fail)
            return proc.stdout

        g(["init", "--quiet"], fail="could not prepare the push")
        shutil.rmtree(clone / ".git" / "hooks", ignore_errors=True)
        (clone / ".git" / "hooks").mkdir(parents=True, exist_ok=True)
        g(["remote", "add", "origin", url], fail="could not prepare the push")

        # ls-remote: 0 the branch exists, 2 it does not (with --exit-code), else a real failure.
        probe = run(["ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}"])
        if probe is None or probe.returncode not in (0, 2):
            raise ActionsError("could not check the incoming branch")
        if probe.returncode == 0:
            if _branch_active(cfg, folder, gh or actions._real_gh()):
                raise ActionsError("an incoming branch for this build already exists")
            g(
                ["push", "--quiet", "origin", "--delete", f"refs/heads/{branch}"],
                fail="could not remove the stale incoming branch",
            )

        g(["checkout", "--quiet", "--orphan", branch], fail="could not prepare the push")
        allowed: set[str] = set()
        try:
            for name, data in kit.files.items():
                dest = clone / KIT_DIR / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                allowed.add(f"{KIT_DIR}/{name}")
        except OSError:
            raise ActionsError("could not stage the build files") from None
        g(["add", "--", KIT_DIR], fail="could not stage the build files")

        b = cfg.builds
        stamp = f"{int(time.time())} +0000"
        who = {
            "GIT_AUTHOR_NAME": b.git_name,
            "GIT_AUTHOR_EMAIL": b.git_email,
            "GIT_COMMITTER_NAME": b.git_name,
            "GIT_COMMITTER_EMAIL": b.git_email,
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_DATE": stamp,
        }
        g(
            ["commit", "--quiet", "--no-verify", "--no-gpg-sign", "-m", f"Incoming build {folder}"],
            fail="commit failed",
            extra=who,
        )
        repo_init._verify_commit(g, cfg, allowed)
        g(["push", "--quiet", "origin", f"HEAD:refs/heads/{branch}"], fail="push failed")


def _run_id_for(
    cfg: Config,
    folder: str,
    since: dt.datetime,
    gh: actions.GhFn,
    sleep: Callable[[float], None],
) -> int:
    """The oldest run of incoming.yml on this branch created at or after `since` (less skew)."""
    oldest = since - dt.timedelta(seconds=actions.CLOCK_SKEW_S)
    args = [
        "run",
        "list",
        "-R",
        cfg.builds.repo,
        "--workflow",
        WORKFLOW,
        "--branch",
        f"{BRANCH_PREFIX}{folder}",
        "--json",
        "databaseId,createdAt",
        "--limit",
        "20",
    ]
    for attempt in range(APPEAR_ATTEMPTS):
        data = actions._json(gh, args)
        found: list[tuple[dt.datetime, int]] = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            created = actions._parse_time(item.get("createdAt"))
            run_id = item.get("databaseId")
            if created is not None and created >= oldest and isinstance(run_id, int):
                found.append((created, run_id))
        if found:
            return min(found)[1]
        if attempt < APPEAR_ATTEMPTS - 1:
            sleep(APPEAR_WAIT_S)
    raise ActionsError("could not find the workflow run")


def wait_publish(
    cfg: Config,
    folder: str,
    since: dt.datetime,
    gh: actions.GhFn | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    limit_s: float = PUBLISH_LIMIT_S,
) -> tuple[int | None, str, str]:
    """Wait for the incoming workflow; returns (run_id, status, reason) with a fixed reason."""
    gh = gh or actions._real_gh()
    try:
        run_id = _run_id_for(cfg, folder, since, gh, sleep)
    except ActionsError as exc:
        return None, "failed", str(exc)
    try:
        conclusion = actions.wait_run(cfg, run_id, limit_s, gh=gh, sleep=sleep, clock=clock)
        if conclusion == "building":
            return run_id, "failed", TIMED_OUT
        status, reason = actions.outcome(cfg, run_id, folder, gh=gh, sleep=sleep)
    except ActionsError as exc:
        return run_id, "failed", str(exc)
    if status not in STATUSES:  # "building": the run is done but its result cannot be read
        return run_id, "failed", reason or actions.UNREADABLE
    return run_id, status, reason
