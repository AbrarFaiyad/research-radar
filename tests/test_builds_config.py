import shutil
from pathlib import Path

import pytest

from radar import settings


@pytest.fixture
def tmp_root(tmp_path):
    """A throwaway repo root with the example config and field profile from the real repo."""
    from radar.config import REPO_ROOT

    (tmp_path / "config").mkdir()
    shutil.copy(
        REPO_ROOT / "config" / "config.example.toml", tmp_path / "config" / "config.example.toml"
    )
    shutil.copy(REPO_ROOT / "config" / "field_profile.md", tmp_path / "config" / "field_profile.md")
    return tmp_path


def test_builds_defaults_off(cfg):
    assert cfg.builds.enabled is False and cfg.builds.mode == "with_digest"
    assert cfg.builds.poll_min == 90
    assert cfg.builds_dir == Path(cfg.builds.work_dir).resolve()
    assert cfg.builds_dir.is_dir()


def test_builds_dir_defaults_to_user_app_data(tmp_path):
    from radar.config import default_builds_dir

    env = {"LOCALAPPDATA": str(tmp_path / "lad"), "XDG_DATA_HOME": str(tmp_path / "xdg")}
    assert default_builds_dir(True, env) == tmp_path / "lad" / "ResearchRadar" / "builds"
    assert default_builds_dir(False, env) == tmp_path / "xdg" / "research-radar" / "builds"
    home = default_builds_dir(False, {})
    assert home == Path.home() / ".local" / "share" / "research-radar" / "builds"
    assert default_builds_dir(True, {}).parts[-4:] == (
        "AppData",
        "Local",
        "ResearchRadar",
        "builds",
    )


def test_default_builds_dir_is_outside_the_data_folder(cfg, tmp_path):
    import os

    cfg.builds.work_dir = ""
    expected = (
        tmp_path / "localappdata" / "ResearchRadar" / "builds"
        if os.name == "nt"
        else tmp_path / "xdg-data" / "research-radar" / "builds"
    )
    assert cfg.builds_dir == expected.resolve() and cfg.builds_dir.is_dir()
    assert cfg.data_dir not in cfg.builds_dir.parents


def test_relative_work_dir_is_under_root(cfg):
    cfg.builds.work_dir = "custom-builds"
    assert cfg.builds_dir == (cfg.root / "custom-builds").resolve()
    cfg.builds_dir.rmdir()


def test_docker_settings_are_gone(cfg):
    for name in ("image", "cpus", "memory_gb", "timeout_min", "max_file_mb", "max_folder_mb"):
        assert not hasattr(cfg.builds, name)
    for name in ("allow_hosts", "claude_model", "max_turns"):
        assert not hasattr(cfg.builds, name)
    assert "builds.cpus" not in settings.BY_ID and "builds.memory_gb" not in settings.BY_ID


def test_old_config_keys_are_ignored(tmp_path):
    from radar.config import REPO_ROOT, load_config

    (tmp_path / "config").mkdir()
    shutil.copy(REPO_ROOT / "config" / "field_profile.md", tmp_path / "config" / "field_profile.md")
    toml = chr(10).join(
        [
            "[builds]",
            "enabled = true",
            "repo = 'o/r'",
            "image = 'x:1'",
            "cpus = 2",
            "memory_gb = 4",
            "timeout_min = 30",
            "max_file_mb = 1",
            "max_folder_mb = 2",
            "allow_hosts = ['a.b']",
            "claude_model = 'opus'",
            "max_turns = 5",
            "poll_min = 20",
        ]
    )
    (tmp_path / "config" / "config.toml").write_text(toml, encoding="utf-8")
    cfg = load_config(root=tmp_path)
    assert cfg.builds.enabled and cfg.builds.repo == "o/r" and cfg.builds.poll_min == 20


def test_poll_min_range():
    f = settings.BY_ID["builds.poll_min"]
    assert settings.coerce(f, 5) == 5 and settings.coerce(f, 240) == 240
    for bad in (4, 241):
        with pytest.raises(ValueError):
            settings.coerce(f, bad)


def test_git_email_must_be_github_noreply():
    f = settings.BY_ID["builds.git_email"]
    assert settings.coerce(f, "1234+me@users.noreply.github.com") == (
        "1234+me@users.noreply.github.com"
    )
    assert settings.coerce(f, "") == ""
    for bad in ("me@gmail.com", "me@users.noreply.github.com.evil.org", "not an email"):
        with pytest.raises(ValueError):
            settings.coerce(f, bad)
    with pytest.raises(ValueError, match="@users.noreply.github.com"):
        settings.coerce(f, "me@gmail.com")
    assert "github.com/settings/emails" in f.help


def test_settings_mention_build_data_location():
    assert "ResearchRadar" in settings.BY_ID["builds.enabled"].help


def test_builds_settings_validate(tmp_root):
    with pytest.raises(settings.SettingsError) as e:
        settings.save(tmp_root, {"builds.mode": "later", "builds.repo": "not a repo"})
    assert set(e.value.errors) == {"builds.mode", "builds.repo"}
    settings.save(tmp_root, {"builds.repo": "AbrarFaiyad/daily-builds", "builds.enabled": True})


def test_builds_defaults():
    from radar.config import BuildsCfg

    b = BuildsCfg()
    assert (b.runner, b.demo_model, b.demo_ctx) == ("local", "gpt-oss:20b", 32768)
    assert (b.demo_model_small, b.demo_ctx_small) == ("qwen3.5:9b", 16384)
    assert (b.plan_model, b.implement_model, b.review_model) == ("haiku", "haiku", "sonnet")
    assert (b.plan_turns, b.implement_turns, b.review_turns) == (20, 60, 30)
    assert (b.container_memory_gb, b.container_cpus, b.container_pids) == (24, 12, 4096)
    assert b.time_limit_min == 90
    assert (b.plan_timeout_min, b.implement_timeout_min, b.review_timeout_min) == (10, 30, 15)


def test_runner_choice_validated():
    cur = {}
    with pytest.raises(settings.SettingsError) as e:
        settings.validate({"builds.runner": "cloud"}, cur)
    assert "builds.runner" in e.value.errors
    assert settings.validate({"builds.runner": "actions"}, cur) == {"builds.runner": "actions"}


@pytest.mark.parametrize(
    "key,lo,hi",
    [
        ("container_memory_gb", 4, 28),
        ("container_cpus", 1, 16),
        ("time_limit_min", 15, 240),
        ("plan_turns", 1, 200),
        ("implement_turns", 1, 200),
        ("review_turns", 1, 200),
        ("demo_ctx", 2048, 131072),
        ("demo_ctx_small", 2048, 131072),
        ("plan_timeout_min", 1, 120),
        ("implement_timeout_min", 1, 120),
        ("review_timeout_min", 1, 120),
    ],
)
def test_ranges(key, lo, hi):
    f = settings.BY_ID[f"builds.{key}"]
    assert settings.coerce(f, lo) == lo and settings.coerce(f, hi) == hi
    for bad in (lo - 1, hi + 1):
        with pytest.raises(ValueError):
            settings.coerce(f, bad)


def test_advanced_builds_fields():
    for key in (
        "plan_model",
        "implement_model",
        "review_model",
        "plan_turns",
        "implement_turns",
        "review_turns",
        "container_memory_gb",
        "container_cpus",
        "container_pids",
        "time_limit_min",
        "demo_ctx",
        "demo_ctx_small",
        "plan_timeout_min",
        "implement_timeout_min",
        "review_timeout_min",
    ):
        assert settings.BY_ID[f"builds.{key}"].advanced, key
    assert not settings.BY_ID["builds.runner"].advanced
    assert settings.BY_ID["builds.runner"].choices == ("local", "actions")


def test_token_roundtrip(monkeypatch):
    import sys
    import types

    from radar.builds import token

    store = {}
    fake = types.ModuleType("keyring")
    fake.set_password = lambda s, u, p: store.__setitem__((s, u), p)
    fake.get_password = lambda s, u: store.get((s, u))
    monkeypatch.setitem(sys.modules, "keyring", fake)
    assert token.get_token() is None
    token.set_token("x" * 40)
    assert token.get_token() == "x" * 40
    assert list(store) == [("research-radar", "claude-subscription-token")]
    assert (token.SERVICE, token.USERNAME) == ("research-radar", "claude-subscription-token")


def test_enabling_builds_requires_repo(tmp_root):
    with pytest.raises(settings.SettingsError) as e:
        settings.save(tmp_root, {"builds.enabled": True})
    assert "builds.repo" in e.value.errors
