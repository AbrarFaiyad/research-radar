import json
import subprocess
from pathlib import Path

import pytest

from radar.builds import token as token_mod
from radar.builds.local import runner
from radar.builds.local.runner import hardware_block, run_local, scratch_dir

FOLDER = "2026-12-01_mace_md-demo"
TOKEN = "sk-ant-oat-" + "z" * 40


def cp(rc=0):
    return subprocess.CompletedProcess([], rc, stdout="", stderr="")


class FakeHttp:
    def __init__(self):
        self.posts = []

    def get(self, url, timeout):
        return {"models": [{"name": "radar-demo"}]} if url.endswith("/api/ps") else {"models": []}

    def post(self, url, payload, timeout):
        self.posts.append(payload)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Fake:
    """Records every docker argv; `on` maps a key to a callback that may act and return a result."""

    def __init__(self, scratch, on=None):
        self.scratch = scratch
        self.calls = []
        self.on = on or {}
        self.copied = {}

    def __call__(self, args, timeout):
        args = list(args)
        self.calls.append(args)
        key = self.key(args)
        if key == "cp":
            src = Path(args[1])
            self.copied = {p.name: p.read_text(encoding="utf-8") for p in src.iterdir()}
        if key == "final":
            (self.scratch / "work" / "demo.ipynb").write_text("{}")
        if key in self.on:
            result = self.on[key](args)
            if result is not None:
                return result
        return cp()

    @staticmethod
    def key(args):
        if args[0] == "run":
            return "start" if "-d" in args else "final"
        if args[0] == "exec":
            return next(p for p in ("plan", "implement", "review") if f"/tmp/{p}.log" in args[-1])
        return args[0]

    def by(self, key):
        return [a for a in self.calls if self.key(a) == key]


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(token_mod, "get_token", lambda: TOKEN)


def go(cfg, fake=None, hardware="cpu", clock=None, http=None, logs=None, **on):
    fake = fake or Fake(scratch_dir(cfg, FOLDER), on)
    result = run_local(
        cfg,
        FOLDER,
        "PROMPT TEXT",
        hardware,
        run=fake,
        http=http or FakeHttp(),
        clock=clock or Clock(),
        log=(logs.append if logs is not None else lambda *_: None),
    )
    return result, fake


def test_happy_path_is_ready_with_status_and_work(cfg, token):
    logs = []
    (status, reason), fake = go(cfg, logs=logs)
    assert (status, reason) == ("ready", "")
    scratch = scratch_dir(cfg, FOLDER)
    assert json.loads((scratch / "status.json").read_text()) == {"ran": True}
    assert (scratch / "work" / "demo.ipynb").exists()
    assert logs == [
        "builds: phase plan",
        "builds: phase implement",
        "builds: phase review",
        "builds: phase final run",
    ]
    assert set(fake.copied) == {"prompt.txt", "plan.md", "implement.md", "review.md"}
    assert fake.copied["prompt.txt"] == "PROMPT TEXT"
    cp_args = fake.by("cp")[0]
    assert cp_args[2].endswith(":/tmp/phases")
    start = fake.by("start")[0]
    assert start[:2] == ["run", "-d"] and start[-2:] == ["sleep", str(90 * 60 + 600)]
    assert start.count("-v") == 1


def test_token_container_outlives_only_its_time_limit(cfg, token):
    _, fake = go(cfg)
    assert fake.by("start")[0][-1] == str(cfg.builds.time_limit_min * 60 + 600)


def test_temp_dir_removed_even_when_env_file_unlink_fails(cfg, token, monkeypatch):
    seen = {}

    def start(args):
        seen["dir"] = Path(args[args.index("--env-file") + 1]).parent

    def boom(self, missing_ok=False):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "unlink", boom)
    go(cfg, start=start)
    assert not seen["dir"].exists()


def test_unexpected_error_mid_build_fails_with_fixed_phrase(cfg, token):
    logs = []

    class Boom(Fake):
        def __call__(self, args, timeout):
            if self.key(list(args)) == "plan":
                raise RuntimeError("secret detail")
            return super().__call__(args, timeout)

    fake = Boom(scratch_dir(cfg, FOLDER))
    (status, reason), fake = go(cfg, fake=fake, logs=logs)
    assert (status, reason) == ("failed", "local build failed")
    removed = {a[2] for a in fake.by("rm")}
    assert {a[a.index("--name") + 1] for a in fake.by("start")} <= removed
    assert any(n.startswith("radar-final-") for n in removed)
    assert not scratch_dir(cfg, FOLDER).exists()
    assert "builds: RuntimeError" in logs and not any("secret" in m for m in logs)


def test_scratch_dir_rejects_bad_folder_names(cfg):
    assert scratch_dir(cfg, FOLDER) == cfg.builds_dir / "scratch" / FOLDER
    for bad in ("../x", "2026-12-01_a_b/../../c", "", "x"):
        with pytest.raises(runner.LocalError):
            scratch_dir(cfg, bad)


def test_phases_use_configured_models_and_turns(cfg, token):
    _, fake = go(cfg)
    cmds = {k: fake.by(k)[0][-1] for k in ("plan", "implement", "review")}
    assert "--model haiku --max-turns 20" in cmds["plan"]
    assert "--model haiku --max-turns 60" in cmds["implement"]
    assert "--model sonnet --max-turns 30" in cmds["review"]
    for phase, cmd in cmds.items():
        assert cmd.startswith(f"cat /tmp/phases/prompt.txt /tmp/phases/{phase}.md | claude -p")
        assert "--permission-mode bypassPermissions" in cmd
    # phase timeouts 10/30/15 min are enforced inside the container too
    assert [fake.by(k)[0][5] for k in ("plan", "implement", "review")] == ["600", "1800", "900"]


def test_failed_pass_does_not_stop_the_next(cfg, token):
    def boom(args):
        raise subprocess.TimeoutExpired(args, 1)

    (status, _), fake = go(cfg, plan=lambda a: cp(1), implement=boom)
    assert status == "ready"
    assert fake.by("review") and fake.by("final")


def test_token_never_in_argv(cfg, token):
    _, fake = go(cfg, hardware="gpu+llm")
    assert fake.calls
    assert not any(TOKEN in part for args in fake.calls for part in args)


def test_env_file_holds_the_token_and_is_deleted_even_on_failure(cfg, token):
    seen = {}

    def start(args):
        path = Path(args[args.index("--env-file") + 1])
        seen["path"], seen["text"] = path, path.read_text(encoding="utf-8")
        assert scratch_dir(cfg, FOLDER) not in path.parents
        raise OSError("docker exploded")

    (status, reason), fake = go(cfg, start=start)
    assert (status, reason) == ("failed", "could not start the build container")
    assert seen["text"] == f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}\n"
    assert not seen["path"].exists() and not seen["path"].parent.exists()
    assert not fake.by("plan") and not scratch_dir(cfg, FOLDER).exists()


def test_env_file_deleted_after_successful_start(cfg, token):
    seen = {}

    def start(args):
        seen["path"] = Path(args[args.index("--env-file") + 1])

    go(cfg, start=start)
    assert not seen["path"].exists()


def test_final_run_has_no_env_file(cfg, token):
    _, fake = go(cfg, hardware="llm")
    final = fake.by("final")[0]
    assert "--env-file" not in final and "-d" not in final
    assert "OPENAI_BASE_URL=http://host.docker.internal:11434/v1" in final
    assert "--gpus" not in final
    assert "papermill demo.ipynb demo.ipynb -k python3 --cwd . --execution-timeout 600" in final[-1]
    # the token container is gone before the final run starts
    rm = ["rm", "-f", fake.by("start")[0][fake.by("start")[0].index("--name") + 1]]
    assert fake.calls.index(rm) < fake.calls.index(final)


def test_gpu_days_pass_gpus_to_both_containers(cfg, token):
    _, fake = go(cfg, hardware="gpu")
    assert "--gpus" in fake.by("start")[0] and "--gpus" in fake.by("final")[0]


def test_final_run_failure_is_ready_not_failed(cfg, token):
    (status, reason), _ = go(cfg, final=lambda a: cp(1))
    assert (status, reason) == ("ready", "")
    status_file = scratch_dir(cfg, FOLDER) / "status.json"
    assert json.loads(status_file.read_text()) == {"ran": False}


def test_caches_and_plan_are_removed_from_work(cfg, token):
    def review(args):
        work = scratch_dir(cfg, FOLDER) / "work"
        (work / "PLAN.md").write_text("plan")
        for name in ("__pycache__", ".ipynb_checkpoints", ".venv", ".git", "sub/__pycache__"):
            (work / name).mkdir(parents=True)
            (work / name / "f").write_text("x")
        (work / "keep.py").write_text("x")

    (status, _), _ = go(cfg, review=review)
    work = scratch_dir(cfg, FOLDER) / "work"
    assert status == "ready"
    assert sorted(p.relative_to(work).as_posix() for p in work.rglob("*")) == [
        "demo.ipynb",
        "keep.py",
        "sub",
    ]


def test_time_limit_stops_and_cleans(cfg, token):
    clock = Clock()

    def implement(args):
        clock.now += 90 * 60

    http = FakeHttp()
    (status, reason), fake = go(cfg, clock=clock, http=http, implement=implement)
    assert (status, reason) == ("failed", "build hit the time limit")
    names = [a[a.index("--name") + 1] for a in fake.by("start")]
    removed = {a[2] for a in fake.by("rm")}
    assert len(names) == 1 and names[0] in removed
    assert any(n.startswith("radar-final-") for n in removed)
    assert not fake.by("review") and not fake.by("final")
    assert not scratch_dir(cfg, FOLDER).exists()
    # once by prepare before the build, once in finally after it
    assert http.posts.count({"model": "radar-demo", "keep_alive": 0}) == 2


def test_docker_calls_are_capped_by_the_time_left(cfg, token):
    clock = Clock()
    timeouts = []

    class Timed(Fake):
        def __call__(self, args, timeout):
            timeouts.append((self.key(list(args)), timeout))
            return super().__call__(args, timeout)

    def plan(args):
        clock.now += 85 * 60

    go(cfg, Timed(scratch_dir(cfg, FOLDER), {"plan": plan}), clock=clock)
    implement = dict(timeouts)["implement"]
    assert implement <= 5 * 60 + 60


def test_tripwire_hit_blocks(cfg, token):
    def review(args):
        (scratch_dir(cfg, FOLDER) / "work" / "x.txt").write_text(f"oops {TOKEN}")

    (status, reason), _ = go(cfg, review=review)
    assert (status, reason) == ("blocked", "token tripwire")
    scratch = scratch_dir(cfg, FOLDER)
    assert scratch.is_dir() and list(scratch.iterdir()) == []


def test_missing_token_fails_without_a_container(cfg, monkeypatch):
    monkeypatch.setattr(token_mod, "get_token", lambda: None)
    (status, reason), fake = go(cfg)
    assert (status, reason) == ("failed", "Claude token not stored")
    assert fake.calls == []


class DownHttp(FakeHttp):
    def get(self, url, timeout):
        raise OSError("refused")

    def post(self, url, payload, timeout):
        raise OSError("refused")


@pytest.mark.parametrize("hardware", ["llm", "gpu+llm"])
def test_ollama_down_fails_llm_days_with_fixed_phrase(cfg, token, hardware):
    (status, reason), fake = go(cfg, http=DownHttp(), hardware=hardware)
    assert (status, reason) == ("failed", "Ollama is not running")
    assert not fake.by("start")


@pytest.mark.parametrize("hardware", ["cpu", "gpu"])
def test_ollama_down_does_not_stop_cpu_or_gpu_days(cfg, token, hardware):
    logs = []
    (status, reason), fake = go(cfg, http=DownHttp(), hardware=hardware, logs=logs)
    assert (status, reason) == ("ready", "")
    assert "OPENAI_BASE_URL" not in " ".join(fake.by("start")[0] + fake.by("final")[0])
    assert "builds: could not unload the demo models" in logs  # post-build unload never fails


def test_post_build_unload_failure_never_fails_the_build(cfg, token):
    class DiesLater(FakeHttp):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def get(self, url, timeout):
            self.calls += 1
            if self.calls > 1:
                raise OSError("refused")
            return super().get(url, timeout)

    (status, reason), _ = go(cfg, http=DiesLater(), hardware="llm")
    assert (status, reason) == ("ready", "")


def test_post_build_unload_odd_reply_never_fails_the_build(cfg, token):
    class OddLater(FakeHttp):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def get(self, url, timeout):
            self.calls += 1
            return {"models": [1]} if self.calls > 1 else super().get(url, timeout)

    logs = []
    (status, reason), _ = go(cfg, http=OddLater(), hardware="llm", logs=logs)
    assert (status, reason) == ("ready", "")
    assert "builds: could not unload the demo models" in logs


def test_unload_runs_after_success(cfg, token):
    http = FakeHttp()
    go(cfg, http=http, hardware="llm")
    assert http.posts[-1] == {"model": "radar-demo", "keep_alive": 0}


def test_stale_scratch_is_replaced(cfg, token):
    scratch = scratch_dir(cfg, FOLDER)
    (scratch / "work").mkdir(parents=True)
    (scratch / "work" / "old.txt").write_text("old")
    (status, _), _ = go(cfg)
    assert status == "ready" and not (scratch / "work" / "old.txt").exists()


def rendered_passes(cfg, hardware):
    """The real prompt for each pass, as the container receives it: task prompt plus phase file."""
    from radar.builds.run import render_prompt
    from radar.config import REPO_ROOT

    template = (REPO_ROOT / "prompts" / "build_task.md").read_text(encoding="utf-8")
    prompt = render_prompt(
        template, "2026-12-01", {}, "prof", hardware=hardware_block(hardware, cfg)
    )
    return [prompt + (runner.PHASES_DIR / f"{p}.md").read_text("utf-8") for p in runner.PHASES]


def test_only_the_hardware_block_states_cpu_or_gpu(cfg):
    for text in rendered_passes(cfg, "gpu"):
        for phrase in ("on CPU", "CPU-only", "CPU only", "CPU", "{{HARDWARE}}"):
            assert phrase not in text
    for text in rendered_passes(cfg, "cpu"):
        assert text.count("Use CPU only") == 1 and text.count("CPU") == 1


def test_hardware_block_values(cfg):
    cpu = hardware_block("cpu", cfg)
    assert "Use CPU only. No GPU, no CUDA." in cpu
    gpu = hardware_block("gpu", cfg)
    assert "NVIDIA GPU" in gpu and "16 GB" in gpu and "CUDA" in gpu
    llm = hardware_block("llm", cfg)
    for needle in ("$OPENAI_BASE_URL", "$RADAR_DEMO_MODEL", "http://host.docker.internal:11434/v1"):
        assert needle in llm
    assert "radar-demo" in llm and "Use CPU only" in llm  # llm days get no --gpus
    both = hardware_block("gpu+llm", cfg)
    assert "16 GB" in both and "9 GB" in both and "radar-demo-small" in both
    assert "$OPENAI_BASE_URL" in both
    for text in (cpu, gpu, llm, both):
        assert text.startswith("- ")
    with pytest.raises(ValueError):
        hardware_block("infeasible", cfg)
