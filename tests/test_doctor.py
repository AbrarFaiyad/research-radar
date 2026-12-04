import httpx

from radar.doctor import Probes, run_checks


def _probes(tmp_path, **kw):
    pw_dir = tmp_path / "ms-playwright"
    (pw_dir / "chromium-1255").mkdir(parents=True, exist_ok=True)
    base = {
        "which": lambda exe: f"C:/bin/{exe}.exe",
        "http_get": lambda url: {"models": [{"name": "mimo-v2.6:latest"}]},
        "password": lambda user: "secret",
        "task_exists": lambda name: True,
        "playwright_dir": pw_dir,
    }
    base.update(kw)
    return Probes(**base)


def _by_name(checks):
    return {c.name: c for c in checks}


def test_all_green_when_everything_present(cfg, tmp_path):
    for d in (cfg.profile_dir, cfg.data_dir / "browser-profile-google"):
        d.mkdir(parents=True)
        (d / "Local State").write_text("{}")
    cfg.email.enabled, cfg.email.to = True, "me@example.org"
    checks = _by_name(run_checks(cfg, _probes(tmp_path)))
    assert all(c.ok for name, c in checks.items() if name != "config file"), {
        n: c.detail for n, c in checks.items() if not c.ok
    }


def test_missing_pieces_have_fixes(cfg, tmp_path):
    def down(url):
        raise httpx.ConnectError("refused")

    cfg.email.enabled, cfg.email.to = True, "me@example.org"
    checks = _by_name(
        run_checks(
            cfg, _probes(tmp_path, http_get=down, which=lambda e: None, password=lambda u: None)
        )
    )
    assert not checks["ollama"].ok and "Ollama" in checks["ollama"].fix
    assert not checks["codex on PATH"].ok and "@openai/codex" in checks["codex on PATH"].fix
    assert not checks["LinkedIn login"].ok and checks["LinkedIn login"].fix == "radar login"
    assert not checks["email password"].ok and "email-setup" in checks["email password"].fix


def test_model_not_pulled(cfg, tmp_path):
    checks = _by_name(run_checks(cfg, _probes(tmp_path, http_get=lambda u: {"models": []})))
    assert checks["ollama"].ok and not checks["local model"].ok
    assert checks["local model"].fix == "ollama pull mimo-v2.6"


def test_mask_hides_personal_details(tmp_path):
    from pathlib import Path

    from radar.doctor import mask

    root = tmp_path / "repo"
    text = (
        f"{root / 'data' / 'browser-profile'} | {Path.home() / 'AppData'} | someone.name@gmail.com"
    )
    out = mask(text, root)
    assert out.startswith(".") and "browser-profile" in out
    assert str(root) not in out and str(Path.home()) not in out
    assert "s***@gmail.com" in out and "someone.name" not in out


def test_model_tag_must_match(cfg, tmp_path):
    cfg.llm.model = "mimo-v2.6:9b-q8"
    checks = _by_name(run_checks(cfg, _probes(tmp_path)))
    assert not checks["local model"].ok  # only :latest is installed
    cfg.llm.model = "mimo-v2.6"
    assert _by_name(run_checks(cfg, _probes(tmp_path)))["local model"].ok


def _builds_probes(tmp_path, **kw):
    base = {
        "repo_visibility": lambda repo: "PUBLIC",
        "gh_scopes": lambda: {"repo", "workflow"},
        "workflow_installed": lambda repo: True,
        "incoming_installed": lambda repo: True,
        "secret_names": lambda repo: {"CLAUDE_CODE_OAUTH_TOKEN"},
        "wsl_installed": lambda: True,
        "docker_up": lambda: True,
        "image_present": lambda: True,
        "gpu_visible": lambda: True,
        "demo_models": lambda cfg: True,
        "token_stored": lambda: True,
    }
    base.update(kw)
    return _probes(tmp_path, **base)


def test_builds_checks_absent_when_disabled(cfg, tmp_path):
    checks = _by_name(run_checks(cfg, _builds_probes(tmp_path)))
    assert "daily-builds repo" not in checks


LOCAL_ROWS = [
    "WSL2 installed",
    "Docker Desktop running",
    "GPU visible in containers",
    "Build image",
    "Demo models",
    "Claude token stored",
]


def test_local_checks_rows(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo, cfg.builds.runner = True, "someone/daily-builds", "local"
    checks = run_checks(cfg, _builds_probes(tmp_path))
    names = [c.name for c in checks]
    start = names.index("workflow installed") + 1
    assert names[start : start + len(LOCAL_ROWS)] == LOCAL_ROWS
    assert "Claude subscription token secret" not in names
    by = _by_name(checks)
    assert all(by[n].ok for n in LOCAL_ROWS)
    assert by["Build image"].action == "build-image"
    assert by["Demo models"].action == "pull-demo-models"
    assert by["Claude token stored"].action == "builds-key"
    assert by["WSL2 installed"].action == "https://learn.microsoft.com/windows/wsl/install"
    assert by["Docker Desktop running"].action == "https://www.docker.com/products/docker-desktop/"
    assert by["GPU visible in containers"].action == ""


def test_local_checks_go_red_and_skip_dependent_probes(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo, cfg.builds.runner = True, "someone/daily-builds", "local"
    calls = []
    probes = _builds_probes(
        tmp_path,
        wsl_installed=lambda: False,
        docker_up=lambda: False,
        image_present=lambda: calls.append("image") or True,
        gpu_visible=lambda: calls.append("gpu") or True,
        demo_models=lambda c: False,
        token_stored=lambda: False,
    )
    by = _by_name(run_checks(cfg, probes))
    assert not any(by[n].ok for n in LOCAL_ROWS)
    assert calls == []  # no image or GPU probe while docker is down
    assert by["GPU visible in containers"].detail == "needs the build image first"


def test_gpu_detail_carries_the_driver_advice(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo, cfg.builds.runner = True, "someone/daily-builds", "local"
    by = _by_name(run_checks(cfg, _builds_probes(tmp_path, gpu_visible=lambda: False)))
    assert "update the NVIDIA driver" in by["GPU visible in containers"].detail


def test_probes_that_raise_report_not_ok(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo, cfg.builds.runner = True, "someone/daily-builds", "local"

    def boom(*a):
        raise RuntimeError("keyring broke")

    probes = _builds_probes(
        tmp_path,
        wsl_installed=boom,
        docker_up=boom,
        demo_models=boom,
        token_stored=boom,
    )
    by = _by_name(run_checks(cfg, probes))
    assert not any(by[n].ok for n in LOCAL_ROWS)
    probes = _builds_probes(tmp_path, gpu_visible=boom, image_present=boom)
    by = _by_name(run_checks(cfg, probes))
    assert not by["Build image"].ok and not by["GPU visible in containers"].ok


def test_build_rows_show_before_builds_are_on(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo, cfg.builds.runner = False, "someone/daily-builds", "local"
    by = _by_name(run_checks(cfg, _builds_probes(tmp_path, wsl_installed=lambda: False)))
    assert all(n in by for n in LOCAL_ROWS) and "daily-builds repo" in by
    assert not by["WSL2 installed"].ok and not by["WSL2 installed"].required
    assert not any(by[n].required for n in LOCAL_ROWS)
    cfg.builds.enabled = True
    assert _by_name(run_checks(cfg, _builds_probes(tmp_path)))["WSL2 installed"].required


def test_no_build_rows_without_repo_when_disabled(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo = False, ""
    assert not set(LOCAL_ROWS) & set(_by_name(run_checks(cfg, _builds_probes(tmp_path))))


def test_actions_runner_keeps_secret_row(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo, cfg.builds.runner = True, "someone/daily-builds", "actions"
    names = [c.name for c in run_checks(cfg, _builds_probes(tmp_path))]
    assert "Claude subscription token secret" in names
    assert not set(LOCAL_ROWS) & set(names)
    secret = _by_name(run_checks(cfg, _builds_probes(tmp_path)))["Claude subscription token secret"]
    assert "Daily builds tab" in secret.fix


def test_wsl_probe_uses_argv_and_allowlisted_env(monkeypatch):
    from types import SimpleNamespace

    from radar import doctor

    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, **kw)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(doctor.os, "name", "nt")
    monkeypatch.setattr(doctor.subprocess, "run", fake_run)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    assert doctor._wsl_installed() is True
    assert seen["argv"] == ["wsl.exe", "--status"] and seen["timeout"] > 0
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"]
    monkeypatch.setattr(doctor.os, "name", "posix")
    assert doctor._wsl_installed() is False


def test_repo_check_has_action_and_goes_green(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo = True, "someone/daily-builds"
    private = _by_name(
        run_checks(cfg, _builds_probes(tmp_path, repo_visibility=lambda r: "PRIVATE"))
    )
    assert not private["daily-builds repo"].ok
    assert private["daily-builds repo"].action == "https://github.com/new"
    assert _by_name(run_checks(cfg, _builds_probes(tmp_path)))["daily-builds repo"].ok


def test_repo_check_needs_repo_set(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo = True, ""
    checks = _by_name(run_checks(cfg, _builds_probes(tmp_path)))
    assert not checks["daily-builds repo"].ok


def _on(cfg):
    cfg.builds.enabled, cfg.builds.repo = True, "someone/daily-builds"
    cfg.builds.runner = "actions"


def test_builds_checks_all_green(cfg, tmp_path):
    _on(cfg)
    checks = _by_name(run_checks(cfg, _builds_probes(tmp_path)))
    for name in (
        "gh signed in with workflow scope",
        "daily-builds repo",
        "workflow installed",
        "Claude subscription token secret",
    ):
        assert checks[name].ok, name


def test_scope_check_fails_without_workflow_scope(cfg, tmp_path):
    _on(cfg)
    c = _by_name(run_checks(cfg, _builds_probes(tmp_path, gh_scopes=lambda: {"repo"}))).get(
        "gh signed in with workflow scope"
    )
    assert c and not c.ok and c.action.startswith("https://") and "workflow" in c.fix
    c = _by_name(run_checks(cfg, _builds_probes(tmp_path, gh_scopes=lambda: None)))[
        "gh signed in with workflow scope"
    ]
    assert not c.ok


def test_workflow_check_offers_repo_setup(cfg, tmp_path):
    _on(cfg)
    c = _by_name(run_checks(cfg, _builds_probes(tmp_path, workflow_installed=lambda r: False)))[
        "workflow installed"
    ]
    assert not c.ok and c.action == "build-init-repo"


def test_local_workflow_check_needs_incoming_too(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo, cfg.builds.runner = True, "someone/daily-builds", "local"
    by = _by_name(run_checks(cfg, _builds_probes(tmp_path, incoming_installed=lambda r: False)))
    assert not by["workflow installed"].ok
    assert "incoming.yml" in by["workflow installed"].detail
    both = _by_name(run_checks(cfg, _builds_probes(tmp_path)))["workflow installed"]
    assert both.ok and "incoming.yml" in both.detail


def test_actions_workflow_check_ignores_incoming(cfg, tmp_path):
    _on(cfg)
    seen = []
    probes = _builds_probes(tmp_path, incoming_installed=lambda r: seen.append(r) or False)
    c = _by_name(run_checks(cfg, probes))["workflow installed"]
    assert c.ok and c.detail == ".github/workflows/build.yml"
    assert seen == []


def test_key_secret_check_offers_add_key(cfg, tmp_path):
    _on(cfg)
    for names in (set(), {"OTHER"}, None):
        c = _by_name(run_checks(cfg, _builds_probes(tmp_path, secret_names=lambda r, n=names: n)))[
            "Claude subscription token secret"
        ]
        assert not c.ok and c.action == "builds-key"


def test_probes_receive_the_configured_repo(cfg, tmp_path):
    _on(cfg)
    seen = []
    run_checks(
        cfg,
        _builds_probes(
            tmp_path,
            workflow_installed=lambda r: seen.append(("wf", r)) or True,
            secret_names=lambda r: seen.append(("sec", r)) or {"CLAUDE_CODE_OAUTH_TOKEN"},
        ),
    )
    assert seen == [("wf", "someone/daily-builds"), ("sec", "someone/daily-builds")]


def test_builds_details_are_masked(cfg, tmp_path):
    cfg.builds.enabled, cfg.builds.repo = True, "me@gmail.com"
    checks = _by_name(run_checks(cfg, _builds_probes(tmp_path)))
    assert "me@gmail.com" not in checks["daily-builds repo"].detail
    assert "m***@gmail.com" in checks["daily-builds repo"].detail


def test_default_probes_use_gh_with_minimal_env(monkeypatch):
    from types import SimpleNamespace

    from radar import doctor
    from radar.builds import actions

    calls = []

    def fake_gh(args, **kw):
        calls.append(args)
        if args[:2] == ["auth", "status"]:
            return SimpleNamespace(
                returncode=0, stdout="  - Token scopes: 'repo', 'workflow'", stderr=""
            )
        if args[0] == "secret":
            return SimpleNamespace(
                returncode=0, stdout='[{"name": "CLAUDE_CODE_OAUTH_TOKEN"}]', stderr=""
            )
        if args[0] == "repo":
            return SimpleNamespace(returncode=0, stdout='{"visibility": "PUBLIC"}', stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr(actions, "gh", fake_gh)
    assert doctor._gh_scopes() == {"repo", "workflow"}
    assert doctor._secret_names("o/r") == {"CLAUDE_CODE_OAUTH_TOKEN"}
    assert doctor._repo_visibility("o/r") == "PUBLIC"
    assert doctor._workflow_installed("o/r") is True
    assert doctor._incoming_installed("o/r") is True
    assert ["api", "repos/o/r/contents/.github/workflows/build.yml"] in calls
    assert ["api", "repos/o/r/contents/.github/workflows/incoming.yml"] in calls


def test_default_probes_fail_closed(monkeypatch):
    from radar import doctor
    from radar.builds import actions

    def boom(args, **kw):
        raise OSError("no gh")

    monkeypatch.setattr(actions, "gh", boom)
    assert doctor._gh_scopes() is None
    assert doctor._secret_names("o/r") is None
    assert doctor._repo_visibility("o/r") is None
    assert doctor._workflow_installed("o/r") is False
