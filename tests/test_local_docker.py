import subprocess
from pathlib import Path

import pytest

from radar.builds.local import docker as dk
from radar.builds.local.docker import (
    LocalError,
    available,
    build_image,
    gpu_visible,
    image_present,
    image_tag,
    prune_old_images,
    remove_leftovers,
    run_argv,
)


def cp(rc=0, out=""):
    return subprocess.CompletedProcess([], rc, stdout=out, stderr="")


class Fake:
    def __init__(self, *results):
        self.calls = []
        self.results = list(results)

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        return self.results.pop(0) if self.results else cp()


def test_run_argv_flags(cfg, tmp_path):
    a = run_argv(cfg, name="b1", scratch=tmp_path, gpu=False, env_file=None, extra_env={})
    for flag in (
        "--rm",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--label",
        "radar-build=1",
        "--pids-limit",
        "4096",
        "--memory",
        "24g",
        "--cpus",
        "12",
    ):
        assert flag in a
    assert "--gpus" not in a
    i = a.index("--add-host")
    assert a[i + 1] == "host.docker.internal:host-gateway"
    mounts = [a[i + 1] for i, x in enumerate(a) if x in ("-v", "--volume", "--mount")]
    assert mounts == [f"{tmp_path.resolve()}:/out"]
    assert a[-1] == image_tag()


def test_run_argv_gpu(cfg, tmp_path):
    a = run_argv(cfg, name="b1", scratch=tmp_path, gpu=True, env_file=None, extra_env={})
    i = a.index("--gpus")
    assert a[i + 1] == "all"


def test_run_argv_env_file_not_values(cfg, tmp_path):
    envf = tmp_path / "e.env"
    a = run_argv(cfg, name="b1", scratch=tmp_path, gpu=False, env_file=envf, extra_env={})
    assert a[a.index("--env-file") + 1] == str(envf)
    assert not any("TOKEN=" in x for x in a)


def test_extra_env_passed_as_e(cfg, tmp_path):
    a = run_argv(
        cfg,
        name="b1",
        scratch=tmp_path,
        gpu=False,
        env_file=None,
        extra_env={"RADAR_DEMO_MODEL": "radar-demo"},
    )
    i = a.index("-e")
    assert a[i + 1] == "RADAR_DEMO_MODEL=radar-demo"


def test_image_tag_changes_with_dockerfile(tmp_path, monkeypatch):
    f = tmp_path / "Dockerfile"
    f.write_text("FROM a\n", encoding="utf-8")
    monkeypatch.setattr(dk, "DOCKERFILE", f)
    t1 = image_tag()
    f.write_text("FROM b\n", encoding="utf-8")
    t2 = image_tag()
    assert t1 != t2
    assert t1.startswith("radar-build:") and len(t1) == len("radar-build:") + 12


def test_image_tag_ignores_line_endings(tmp_path, monkeypatch):
    f = tmp_path / "Dockerfile"
    monkeypatch.setattr(dk, "DOCKERFILE", f)
    f.write_bytes(b"FROM a\nRUN x\n")
    lf = image_tag()
    f.write_bytes(b"FROM a\r\nRUN x\r\n")
    assert image_tag() == lf


def test_available_false_when_docker_fails():
    assert available(Fake(cp(1))) is False
    assert available(Fake(cp(0))) is True


def test_available_false_when_docker_missing():
    def boom(args, timeout):
        raise FileNotFoundError

    assert available(boom) is False


def test_image_present_and_gpu_visible():
    f = Fake(cp(0))
    assert image_present(f) is True
    assert f.calls[0][:2] == ["image", "inspect"]
    f = Fake(cp(0))
    assert gpu_visible(f) is True
    assert f.calls[0] == ["run", "--rm", "--gpus", "all", image_tag(), "nvidia-smi", "-L"]
    assert gpu_visible(Fake(cp(1))) is False


def test_build_image_error_is_fixed_phrase():
    with pytest.raises(LocalError) as e:
        build_image(Fake(cp(1, "SECRET docker output")))
    assert str(e.value) == "could not build the image"


def test_remove_leftovers_filters_label():
    f = Fake(cp(0, "abc\ndef\n"), cp(0))
    assert remove_leftovers(f) == 2
    assert f.calls[0] == ["ps", "-aq", "--filter", "label=radar-build=1"]
    assert f.calls[1] == ["rm", "-f", "abc", "def"]


def test_prune_old_images_removes_only_other_tags():
    current = image_tag()
    f = Fake(cp(0, f"radar-build:old1\n{current}\nradar-build:old2\n"), cp(0), cp(1))
    assert prune_old_images(f) == 1
    assert f.calls[0] == ["images", "--format", "{{.Repository}}:{{.Tag}}", "radar-build"]
    assert f.calls[1:] == [["rmi", "radar-build:old1"], ["rmi", "radar-build:old2"]]


def test_prune_old_images_listing_failure_removes_nothing():
    f = Fake(cp(1, "radar-build:old1\n"))
    assert prune_old_images(f) == 0
    assert len(f.calls) == 1


def test_remove_leftovers_none():
    f = Fake(cp(0, ""))
    assert remove_leftovers(f) == 0
    assert len(f.calls) == 1


def test_guard_blocks_real_docker():
    with pytest.raises(AssertionError):
        dk.docker(["info"], 5)


def test_real_docker_fixture_builds_argv(real_docker, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["env"] = kw["env"]
        return cp(0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    real_docker(["info"], 5)
    assert seen["argv"][1:] == ["info"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"]


DOCKERFILE_TEXT = (Path(dk.__file__).parent / "Dockerfile").read_text(encoding="utf-8")


def test_dockerfile_pins_and_drops_root():
    lines = [x.strip() for x in DOCKERFILE_TEXT.splitlines()]
    froms = [x for x in lines if x.startswith("FROM ")]
    assert len(froms) == 1
    assert ":" in froms[0] and "latest" not in froms[0]
    assert "@anthropic-ai/claude-code@2.1.329" in DOCKERFILE_TEXT
    assert "USER builder" in lines
    assert "sha256sum -c" in DOCKERFILE_TEXT
    assert "sudo" not in DOCKERFILE_TEXT.lower()
    assert "WORKDIR /out/work" in lines


def _rc(code):
    import subprocess

    return subprocess.CompletedProcess([], code, "", "")


def test_ensure_running_returns_at_once_when_docker_answers():
    from radar.builds.local import docker as d

    launched = []
    assert d.ensure_running(run=lambda a, t: _rc(0), launch=lambda: launched.append(1) or True)
    assert launched == []


def test_ensure_running_starts_desktop_and_waits_for_the_engine():
    from radar.builds.local import docker as d

    answers = iter([1, 1, 1, 0])
    slept = []
    ok = d.ensure_running(
        run=lambda a, t: _rc(next(answers)),
        launch=lambda: True,
        wait_s=60,
        poll_s=5,
        sleep=slept.append,
    )
    assert ok and slept == [5, 5, 5]


def test_ensure_running_gives_up_after_the_wait_or_without_desktop():
    from radar.builds.local import docker as d

    down = lambda a, t: _rc(1)  # noqa: E731
    slept = []
    assert not d.ensure_running(
        run=down, launch=lambda: True, wait_s=20, poll_s=5, sleep=slept.append
    )
    assert len(slept) == 4
    assert not d.ensure_running(run=down, launch=lambda: False, sleep=slept.append)
    assert len(slept) == 4
