"""Run one daily build: pick an item, build it, publish it, record the result.

With `builds.runner == "local"` the build runs in Docker on this PC and is published through
an incoming branch; with "actions" it runs in the GitHub Actions workflow.

Privacy: only the public item fields, the committed field profile and the folder name are sent.
Reasons in records are fixed phrases, never workflow output or file contents.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from radar.builds import actions as actions_module
from radar.builds import scan
from radar.builds import token as token_module
from radar.builds.actions import ActionsError
from radar.builds.local import docker as docker_module
from radar.builds.local import llm as llm_module
from radar.builds.local import publish as publish_module
from radar.builds.local import runner as runner_module
from radar.builds.local import tripwire
from radar.builds.local.runner import hardware_block, scratch_dir
from radar.builds.select import (
    HARDWARE_CPU,
    HARDWARE_LOCAL,
    History,
    HistoryCorrupt,
    folder_name,
    pick,
)

DONE = ("published", "did_not_run")
SYNC_LIMIT_S = 0  # sync polls each building record once
PROFILE_REL = "config/field_profile.md"
GIT_ENV_ALLOW = ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
GIT_TIMEOUT_S = 30
NOT_COMMITTED = "field profile not committed"
UNCOMMITTED = "field profile has uncommitted changes"
GONE = actions_module.GONE
STILL_RUNNING = "a build is still running"
NOT_FOUND = "workflow started but run not found"
UNREADABLE = actions_module.UNREADABLE
PROMPT_MAX_CHARS = 60_000
PROMPT_BLOCKING = ("personal information", "local path", "secret pattern")
TEMPLATE_RE = re.compile(r"\{\{(DAY|FIELD_PROFILE|ITEM_JSON|HARDWARE)\}\}")
# Local runner: fixed phrases for skips (before any Claude turn) and failures
DOCKER_DOWN = "Docker is not running"
NO_IMAGE = "build image missing"
NO_PUBLISH_WORKFLOW = "publish workflow missing"
NO_TOKEN = runner_module.NO_TOKEN  # "Claude token not stored"
NO_MODEL = "demo model not available"
LEAK_BLOCKED = "leak scan blocked the build"
LOCAL_FAILED = "local build failed"
INTERRUPTED = "build was interrupted"
DEMO_MODELS = {"llm": llm_module.DEMO, "gpu+llm": llm_module.DEMO_SMALL}
# wait_publish failures after which the incoming run may still have published
MAY_STILL_PUBLISH = (publish_module.TIMED_OUT, actions_module.UNREACHABLE, UNREADABLE)
LOCAL_MARGIN_MIN = 10  # setup, container stop, leak scan and push around the timed parts


@dataclass
class BuildRecord:
    day: str
    status: str  # published | did_not_run | blocked | failed | skipped | building
    package: str = ""
    folder: str = ""
    url: str = ""
    reason: str = ""
    seconds: float = 0
    run_id: int | None = None
    runner: str = "actions"  # local | actions
    started: str = ""  # UTC ISO time a local build started; only on its `building` record
    phase: str = ""  # what a local build is doing now; only on its `building` record


def local_limit_min(cfg) -> float:
    """The longest a local build can take, publish wait included."""
    return cfg.builds.time_limit_min + publish_module.PUBLISH_LIMIT_S / 60 + LOCAL_MARGIN_MIN


class LocalSteps:
    """The real local-build steps; tests pass a fake with the same methods."""

    @staticmethod
    def available() -> bool:
        return docker_module.ensure_running()

    @staticmethod
    def image_present() -> bool:
        return docker_module.image_present()

    @staticmethod
    def get_token() -> str | None:
        return token_module.get_token()

    @staticmethod
    def model_present(cfg, name: str) -> bool:
        return llm_module.model_present(cfg, name)

    @staticmethod
    def run_local(cfg, folder: str, prompt: str, hardware: str, *, log: Callable):
        return runner_module.run_local(cfg, folder, prompt, hardware, log=log)

    @staticmethod
    def prepare_kit(cfg, scratch: Path):
        return publish_module.prepare_kit(cfg, scratch)

    @staticmethod
    def push_incoming(cfg, folder: str, kit) -> str:
        return publish_module.push_incoming(cfg, folder, kit)

    @staticmethod
    def start_publish(cfg, folder: str, sha: str) -> None:
        publish_module.dispatch(cfg, folder, sha)

    @staticmethod
    def find_publish_run(cfg, folder: str, since: dt.datetime) -> int:
        return publish_module.find_run(cfg, folder, since)

    @staticmethod
    def wait_publish(cfg, folder: str, run_id: int):
        return publish_module.wait_publish(cfg, folder, run_id)

    @staticmethod
    def delete_incoming(cfg, folder: str) -> bool:
        return publish_module.delete_incoming(cfg, folder)

    @staticmethod
    def remove_leftovers() -> int:
        return docker_module.remove_leftovers()

    @staticmethod
    def publish_workflow_installed(cfg) -> bool:
        return publish_module.workflow_installed(cfg)

    @staticmethod
    def build_image() -> None:
        return docker_module.build_image()

    @staticmethod
    def prune_images() -> None:
        docker_module.prune_old_images()


def render_prompt(template: str, day: str, item: dict, profile: str, *, hardware: str) -> str:
    """Fill the template in one pass, so text inside a value is never treated as a placeholder."""
    values = {
        "DAY": day,
        "FIELD_PROFILE": profile.strip(),
        "ITEM_JSON": json.dumps(item, indent=2, ensure_ascii=False),
        "HARDWARE": hardware,
    }
    return TEMPLATE_RE.sub(lambda m: values[m.group(1)], template)


def _committed_profile(root: Path) -> tuple[str | None, str]:
    """The field profile as committed at HEAD, or (None, skip reason).

    The setup wizard and the Field profile tab rewrite the working copy, possibly with
    CV-derived text, so only the committed version may reach the build.
    """
    env = {k: v for k, v in os.environ.items() if k.upper() in GIT_ENV_ALLOW}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    argv = ["git", "-c", f"safe.directory={Path(root).as_posix()}", "show", f"HEAD:{PROFILE_REL}"]
    try:
        proc = subprocess.run(  # noqa: S603 - argv list, no shell
            argv, cwd=root, env=env, capture_output=True, timeout=GIT_TIMEOUT_S, check=False
        )
        if proc.returncode != 0:
            return None, NOT_COMMITTED
        committed = proc.stdout.decode("utf-8").replace("\r\n", "\n")
        working = (Path(root) / PROFILE_REL).read_bytes().decode("utf-8").replace("\r\n", "\n")
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return None, NOT_COMMITTED
    if committed != working:
        return None, UNCOMMITTED
    return committed, ""


def _prompt_leaks(cfg, prompt: str) -> bool:
    """True when the outgoing prompt carries personal markers, local paths or key patterns.

    High-entropy findings are ignored: public item text legitimately holds hashes and URLs.
    """
    findings = scan.scan_bytes("prompt", prompt.encode("utf-8"), scan.personal_markers(cfg))
    return any(
        f.reason.startswith(PROMPT_BLOCKING) and "(high-entropy" not in f.reason for f in findings
    )


def _status_of(path: Path) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("status") if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_record(record: BuildRecord, digest_folder: Path | None, records_dir: Path) -> None:
    data = asdict(record)
    if record.status == "published":
        data.pop("reason")
    if not record.started:
        data.pop("started")
    if record.status != "building":
        data.pop("phase")
    text = json.dumps(data, indent=2)
    records_dir.mkdir(parents=True, exist_ok=True)
    paths = [records_dir / f"{record.day}.json"]
    if digest_folder is not None:
        digest_folder.mkdir(parents=True, exist_ok=True)
        paths.insert(0, digest_folder / "build.json")
    for path in paths:
        current = _status_of(path)
        if record.status not in DONE and current in DONE:
            continue  # a later skip or failure must not hide the day's published build
        if record.status == "skipped" and current == "building":
            continue  # a skip must not hide a build that is still running
        path.write_text(text, encoding="utf-8")


def record_skip(
    cfg, day: str, reason: str, digest_folder: Path | None = None, log: Callable = print
) -> BuildRecord:
    """Write a skipped record for a build that never started (no digest, lock)."""
    record = BuildRecord(day=day, status="skipped", reason=reason)
    try:
        _write_record(record, digest_folder, cfg.builds_dir / "records")
    except OSError:
        log("builds: could not write the build record")
    return record


def read_record(cfg, day: str) -> BuildRecord | None:
    """The day's record, or None."""
    try:
        data = json.loads((cfg.builds_dir / "records" / f"{day}.json").read_text("utf-8"))
        fields = BuildRecord.__dataclass_fields__
        return BuildRecord(**{k: v for k, v in data.items() if k in fields})
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _save(
    cfg, record: BuildRecord, digest_folder: Path | None, log: Callable, track: bool = True
) -> None:
    """Write the record; add finished builds to the history (not `building`)."""
    try:
        _write_record(record, digest_folder, cfg.builds_dir / "records")
    except OSError:
        log("builds: could not write the build record")
    if track and record.package and record.status not in ("building", "skipped"):
        try:
            history = History(cfg.builds_dir / "history.json")
            if record.url:
                history.add_published(record.package, record.folder, record.url)
            else:
                history.add_attempt(record.package, record.status, record.reason)
        except (HistoryCorrupt, OSError):
            log("builds: could not update the build history")
    log(f"builds: {record.status}" + (f" ({record.reason})" if record.reason else ""))


def _local_preflight(cfg, hardware: str, local, log: Callable = print) -> str:
    """The skip reason when this PC cannot build today, else "". Runs before any Claude turn."""
    if not local.available():
        return DOCKER_DOWN
    if not local.image_present():
        log("builds: phase image")
        try:
            local.build_image()
        except Exception:  # noqa: BLE001 - a failed image build is a skip, not a crash
            return NO_IMAGE
        with contextlib.suppress(Exception):  # old images are only cleaned up, best effort
            local.prune_images()
    try:
        stored = bool((local.get_token() or "").strip())
    except Exception:  # noqa: BLE001 - an unreadable Credential Manager is a missing token
        stored = False
    if not stored:
        return NO_TOKEN
    try:
        published = bool(local.publish_workflow_installed(cfg))
    except Exception:  # noqa: BLE001 - a check that cannot be made counts as missing
        published = False
    if not published:
        return NO_PUBLISH_WORKFLOW
    model = DEMO_MODELS.get(hardware)
    if model:
        try:
            present = local.model_present(cfg, model)
        except Exception:  # noqa: BLE001 - Ollama down or an odd reply: no model
            present = False
        if not present:
            return NO_MODEL
    return ""


def _wipe_scratch(cfg, folder: str, log: Callable) -> None:
    """Delete the build's scratch folder; it never outlives the build."""
    try:
        path = scratch_dir(cfg, folder)
        if os.path.lexists(path):
            tripwire.wipe(path)
    except Exception:  # noqa: BLE001 - cleanup never breaks the daily run
        log("builds: could not delete the scratch folder")


def _phase_logger(cfg, day: str, folder: str, digest_folder: Path, log: Callable) -> Callable:
    """A log that also keeps the day's building record showing the phase a line announces."""
    prefix = "builds: phase "

    def build_log(line):
        log(line)
        if not isinstance(line, str) or not line.startswith(prefix):
            return
        phase = line[len(prefix) :].strip()
        try:
            rec = read_record(cfg, day)
            if rec is None or rec.status != "building" or rec.folder != folder:
                return
            _write_record(replace(rec, phase=phase), digest_folder, cfg.builds_dir / "records")
        except OSError:
            pass  # the phase is only shown; it must never break the build

    return build_log


def _build_on_pc(
    cfg,
    folder: str,
    prompt: str,
    hardware: str,
    local,
    log: Callable,
    *,
    on_run: Callable[[int], None] | None = None,
) -> tuple[str, str, int | None]:
    """Build in the local sandbox and publish through the incoming branch.

    Returns (status, reason, run_id). Never raises: anything unexpected is a failed build.
    The scratch folder is deleted in every case.
    """
    run_id = None
    pushed = False
    try:
        status, reason = local.run_local(cfg, folder, prompt, hardware, log=log)
        if status == "ready":
            kit = local.prepare_kit(cfg, scratch_dir(cfg, folder))
            if kit is None:
                status, reason = "blocked", LEAK_BLOCKED
            else:
                log("builds: phase publish")
                since = dt.datetime.now(dt.UTC)
                try:
                    sha = local.push_incoming(cfg, folder, kit)
                    pushed = True
                    local.start_publish(cfg, folder, sha)
                    run_id = local.find_publish_run(cfg, folder, since)
                except ActionsError as exc:
                    status, reason = "failed", str(exc)
                else:
                    if on_run is not None:
                        # saved now, so a crash while waiting leaves a record sync can finish
                        on_run(run_id)
                    status, reason = local.wait_publish(cfg, folder, run_id)
                    if status == "failed" and reason in MAY_STILL_PUBLISH:
                        # the publish run may still land: sync_builds finishes it later
                        status = "building"
        elif status not in ("failed", "blocked"):
            status, reason = "failed", LOCAL_FAILED
    except Exception as exc:  # noqa: BLE001 - a build must never break the daily run
        log(f"builds: local build crashed: {exc.__class__.__name__}")
        status, reason = "failed", LOCAL_FAILED
    finally:
        if pushed and status in ("failed", "blocked"):
            with contextlib.suppress(Exception):
                local.delete_incoming(cfg, folder)  # never leave a public branch behind
        _wipe_scratch(cfg, folder, log)
    return status, reason, run_id


def _overdue(cfg, rec: BuildRecord, day: str) -> bool:
    """True when a local build started longer ago than any local build can take.

    A record without a readable start time counts as overdue from the next day on.
    """
    try:
        started = dt.datetime.fromisoformat(rec.started)
        if started.tzinfo is None:
            raise ValueError("naive time")
    except (TypeError, ValueError):
        return rec.day < day
    age = dt.datetime.now(dt.UTC) - started
    return age > dt.timedelta(minutes=local_limit_min(cfg))


def _close_interrupted(cfg, day: str, local, log: Callable) -> None:
    """Mark overdue local builds still `building` as interrupted and clean up after them.

    A local build lives inside the process that started it, so one still `building` after the
    longest a build can take was cut off by a crash, a reboot or the end of the daily run.
    One with a run id is waiting for its incoming run: sync_builds finishes it.
    """
    found = False
    for path in sorted((cfg.builds_dir / "records").glob("*.json")):
        rec = read_record(cfg, path.stem)
        if (
            rec is None
            or rec.status != "building"
            or rec.runner != "local"
            or rec.run_id is not None
            or not _overdue(cfg, rec, day)
        ):
            continue
        found = True
        final = replace(rec, status="failed", reason=INTERRUPTED, started="")
        folders = _digest_folders(cfg, rec)
        _save(cfg, final, folders[0] if folders else None, log)
        for extra in folders[1:]:
            with contextlib.suppress(OSError):
                _write_record(final, extra, cfg.builds_dir / "records")
        if rec.folder:
            _wipe_scratch(cfg, rec.folder, log)
    if found:
        try:
            local.remove_leftovers()
        except Exception:  # noqa: BLE001 - the build's own start cleans up too
            log("builds: could not remove leftover build containers")


def run_build(
    cfg,
    digest_folder: Path,
    result: dict,
    *,
    actions=actions_module,
    local=None,
    today: dt.date | None = None,
    log: Callable = print,
    retry: bool = False,
) -> BuildRecord:
    start = time.monotonic()
    day = (today or dt.date.today()).isoformat()
    cand = None
    folder = ""
    run_id: int | None = None
    b = cfg.builds
    on_pc = b.runner == "local"
    runner = "local" if on_pc else "actions"
    local = local if local is not None else LocalSteps

    def finish(status: str, reason: str = "", url: str = "") -> BuildRecord:
        record = BuildRecord(
            day=day,
            status=status,
            package=cand.package if cand else "",
            folder=folder,
            url=url,
            reason=reason,
            seconds=round(time.monotonic() - start, 1),
            run_id=run_id,
            runner=runner,
        )
        _save(cfg, record, Path(digest_folder), log)
        return record

    if not b.enabled:
        return finish("skipped", "builds disabled")
    if not b.repo:
        return finish("skipped", "no target repo")
    _close_interrupted(cfg, day, local, log)
    profile, why = _committed_profile(cfg.root)
    if profile is None:
        return finish("skipped", why)
    history = History(cfg.builds_dir / "history.json")
    try:
        if history.published_on(day):
            return finish("skipped", "already published today")
        if not retry and _status_of(cfg.builds_dir / "records" / f"{day}.json") == "building":
            return finish("skipped", STILL_RUNNING)
        # GitHub-hosted runners have no GPU and no local LLM
        cand, reason = pick(result, history.built(), HARDWARE_LOCAL if on_pc else HARDWARE_CPU)
    except HistoryCorrupt:
        return finish("skipped", "build history file is corrupt")
    if cand is None:
        return finish("skipped", reason)

    folder = folder_name(day, cand.package, cand.title)
    hardware = cand.hardware if on_pc else "cpu"
    try:
        template = (cfg.root / "prompts" / "build_task.md").read_text(encoding="utf-8")
        prompt = render_prompt(
            template, day, cand.item, profile, hardware=hardware_block(hardware, cfg)
        )
    except OSError:
        return finish("failed", "could not prepare the build prompt")
    if len(prompt) > PROMPT_MAX_CHARS:
        return finish("skipped", "build prompt too long")
    if _prompt_leaks(cfg, prompt):
        return finish("skipped", "build prompt contains personal information")

    if on_pc:
        try:
            why = _local_preflight(cfg, hardware, local, log)
        except Exception as exc:  # noqa: BLE001 - a build must never break the daily run
            log(f"builds: local build crashed: {exc.__class__.__name__}")
            return finish("failed", LOCAL_FAILED)
        if why:
            return finish("skipped", why)
        started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        build_log = _phase_logger(cfg, day, folder, Path(digest_folder), log)

        def save_running(rid: int) -> None:
            # keeps the phase the build has reached (the publish phase is logged just before)
            prior = read_record(cfg, day)
            _save(
                cfg,
                BuildRecord(
                    day,
                    "building",
                    cand.package,
                    folder,
                    run_id=rid,
                    runner="local",
                    started=started,
                    phase=prior.phase if prior and prior.folder == folder else "",
                ),
                Path(digest_folder),
                log,
            )

        # Written now, so a crash while building is found and closed by the next local run.
        _save(
            cfg,
            BuildRecord(day, "building", cand.package, folder, runner="local", started=started),
            Path(digest_folder),
            log,
        )
        log(f"builds: starting {cand.package} on this PC")
        status, reason, run_id = _build_on_pc(
            cfg, folder, prompt, hardware, local, build_log, on_run=save_running
        )
        return finish(status, reason, actions.url(cfg, folder) if status in DONE else "")

    names = actions.secret_names(b.repo)
    if names is None:
        return finish("skipped", "could not check the repo secrets")
    if actions_module.SECRET_NAME not in names:
        return finish("skipped", "subscription token secret not set in the repo")

    since = dt.datetime.now(dt.UTC)
    try:
        log(f"builds: starting {cand.package}")
        actions.dispatch(cfg, folder, prompt)
    except ActionsError as exc:
        return finish("failed", str(exc))
    try:
        run_id = actions.find_run(cfg, folder, since)
    except ActionsError:
        # The workflow may still publish, so this is not a history attempt.
        record = BuildRecord(
            day,
            "failed",
            cand.package,
            folder,
            reason=NOT_FOUND,
            seconds=round(time.monotonic() - start, 1),
        )
        _save(cfg, record, Path(digest_folder), log, track=False)
        return record
    # Written now, so a crash or a restart while waiting never starts a second build.
    _save(
        cfg,
        BuildRecord(day, "building", cand.package, folder, run_id=run_id),
        Path(digest_folder),
        log,
    )

    try:
        state = actions.wait_run(cfg, run_id, b.poll_min * 60)
    except ActionsError as exc:
        if str(exc) == actions_module.GONE:
            return finish("failed", GONE)
        return finish("building", str(exc))
    if state == "building":
        return finish("building")
    status, reason = actions.outcome(cfg, run_id, folder)
    return finish(status, reason, actions.url(cfg, folder) if status in DONE else "")


def _digest_folders(cfg, record: BuildRecord) -> list[Path]:
    """Digest folders of the record's day whose build.json is the same still-running build."""
    out = []
    for path in sorted(cfg.digests_dir.glob(f"{record.day}*")):
        try:
            marker = json.loads((path / "build.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(marker, dict)
            and marker.get("status") == "building"
            and marker.get("run_id") == record.run_id
        ):
            out.append(path)
    return out


def sync_builds(cfg, actions=actions_module, log: Callable = print) -> list[BuildRecord]:
    """Finish every `building` record whose workflow run has ended. Returns the finished ones."""
    done: list[BuildRecord] = []
    for path in sorted((cfg.builds_dir / "records").glob("*.json")):
        rec = read_record(cfg, path.stem)
        if rec is None or rec.status != "building" or not isinstance(rec.run_id, int):
            continue
        try:
            state = actions.wait_run(cfg, rec.run_id, SYNC_LIMIT_S)
            if state == "building":
                continue
            status, reason = actions.outcome(cfg, rec.run_id, rec.folder)
            if reason == UNREADABLE:
                continue  # keep it building; the next sync tries again
        except ActionsError as exc:
            if str(exc) != GONE:
                log(f"builds: could not check the run for {rec.day}")
                continue
            status, reason = "failed", GONE
        final = BuildRecord(
            day=rec.day,
            status=status,
            package=rec.package,
            folder=rec.folder,
            url=actions.url(cfg, rec.folder) if status in DONE else "",
            reason=reason,
            seconds=rec.seconds,
            run_id=rec.run_id,
            runner=rec.runner,
        )
        folders = _digest_folders(cfg, rec)
        _save(cfg, final, folders[0] if folders else None, log)
        for extra in folders[1:]:
            try:
                _write_record(final, extra, cfg.builds_dir / "records")
            except OSError:
                log("builds: could not write the build record")
        done.append(final)
    return done
