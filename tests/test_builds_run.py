import datetime as dt
import json
import subprocess

import pytest

from radar.builds import actions as actions_module
from radar.builds import run as run_mod
from radar.builds.actions import ActionsError
from radar.builds.run import render_prompt, run_build, sync_builds
from radar.builds.select import NO_ITEM

DAY = dt.date(2026, 11, 21)
URL_PREFIX = "https://github.com/owner/daily/tree/main/"
SHA = "0123456789abcdef0123456789abcdef01234567"


class FakeActions:
    """Stands in for radar.builds.actions: records calls, returns what the test sets."""

    url = staticmethod(actions_module.url)

    def __init__(
        self,
        *,
        state="success",
        outcome=("published", ""),
        run_id=77,
        dispatch_exc=None,
        find_exc=None,
        wait_exc=None,
        secrets=frozenset({actions_module.SECRET_NAME}),
    ):
        self.state, self.result, self.run_id = state, outcome, run_id
        self.dispatch_exc, self.find_exc, self.wait_exc = dispatch_exc, find_exc, wait_exc
        self.secrets = secrets
        self.calls = []

    def secret_names(self, repo):
        self.calls.append(("secret_names", repo))
        return None if self.secrets is None else set(self.secrets)

    def dispatch(self, cfg, folder, prompt):
        self.calls.append(("dispatch", folder, prompt))
        if self.dispatch_exc:
            raise self.dispatch_exc

    def find_run(self, cfg, folder, since):
        self.calls.append(("find_run", folder))
        if self.find_exc:
            raise self.find_exc
        return self.run_id

    def wait_run(self, cfg, run_id, limit_s):
        self.calls.append(("wait_run", run_id, limit_s))
        if self.wait_exc:
            raise self.wait_exc
        return self.state

    def outcome(self, cfg, run_id, folder):
        self.calls.append(("outcome", run_id, folder))
        return self.result

    def names(self):
        return [c[0] for c in self.calls]


def item(**kw):
    base = {
        "title": "MACE LoRA finetune",
        "kind": "paper",
        "code_url": "https://github.com/ACEsuit/mace",
        "license": "MIT",
        "cpu_demo": True,
        "what": "w",
        "relevance": "zed-private-marker core",
        "post_ids": ["p1"],
    }
    base.update(kw)
    return base


@pytest.fixture
def result():
    return {
        "items": [item()],
        "rejected": [{"post_id": "p2", "reason": "zed-private-marker"}],
        "podcast_focus": "owner@fakemail.example",
    }


@pytest.fixture
def digest(tmp_path):
    d = tmp_path / "digests" / "2026-11-21"
    d.mkdir(parents=True)
    return d


def git(*args, cwd):
    return subprocess.run(
        ["git", "-c", "safe.directory=*", "-c", "core.autocrlf=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


PROFILE = "# Field profile\nCOMMITTED-PROFILE-LINE\n"


@pytest.fixture
def git_root(tmp_path):
    """A throwaway repo root with a committed field profile and the real build prompt."""
    import shutil

    from radar.config import REPO_ROOT

    root = tmp_path / "repo"
    (root / "config").mkdir(parents=True)
    (root / "prompts").mkdir()
    shutil.copy(REPO_ROOT / "prompts" / "build_task.md", root / "prompts" / "build_task.md")
    (root / "config" / "field_profile.md").write_bytes(PROFILE.encode("utf-8"))
    git("init", "-q", "-b", "main", cwd=root)
    git("add", "config/field_profile.md", cwd=root)
    git("-c", "user.name=t", "-c", "user.email=t@x.y", "commit", "-q", "-m", "p", cwd=root)
    return root


@pytest.fixture
def on_cfg(cfg, git_root):
    cfg.builds.enabled = True
    cfg.builds.repo = "owner/daily"
    cfg.builds.runner = "actions"
    cfg.root = git_root
    return cfg


def go(cfg, digest, result, **kw):
    kw.setdefault("actions", FakeActions())
    kw.setdefault("today", DAY)
    kw.setdefault("log", lambda *_: None)
    return run_build(cfg, digest, result, **kw)


def records(cfg, day="2026-11-21"):
    return json.loads((cfg.builds_dir / "records" / f"{day}.json").read_text("utf-8"))


def history(cfg):
    path = cfg.builds_dir / "history.json"
    return (
        json.loads(path.read_text("utf-8")) if path.exists() else {"published": [], "attempts": []}
    )


def test_only_the_prompt_and_folder_are_sent(on_cfg, digest, result, monkeypatch):
    monkeypatch.setenv("RADAR_PRIVATE_MARKERS", "zed-private-marker")
    fake = FakeActions()
    rec = go(on_cfg, digest, result, actions=fake)
    _, folder, prompt = fake.calls[1]
    assert folder == rec.folder and folder.startswith("2026-11-21_mace_")
    assert "MACE LoRA finetune" in prompt and "COMMITTED-PROFILE-LINE" in prompt
    for word in ("zed-private-marker", "owner@fakemail", "relevance", "post_ids", "rejected"):
        assert word not in prompt
    for word in ("podcast_focus", "cpu_demo"):
        assert word not in prompt


def test_published(on_cfg, digest, result):
    fake = FakeActions()
    rec = go(on_cfg, digest, result, actions=fake)
    assert rec.status == "published" and rec.url == URL_PREFIX + rec.folder
    assert rec.package == "mace" and rec.run_id == 77
    assert fake.names() == ["secret_names", "dispatch", "find_run", "wait_run", "outcome"]
    assert fake.calls[3] == ("wait_run", 77, on_cfg.builds.poll_min * 60)
    assert history(on_cfg)["published"] == [
        {"package": "mace", "folder": rec.folder, "url": rec.url}
    ]
    data = json.loads((digest / "build.json").read_text(encoding="utf-8"))
    assert set(data) == {"day", "status", "package", "folder", "url", "seconds", "run_id", "runner"}
    assert data["runner"] == "actions"
    assert records(on_cfg) == data


def test_did_not_run_is_published_to_history_with_reason(on_cfg, digest, result):
    fake = FakeActions(outcome=("did_not_run", "build did not run"))
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("did_not_run", "build did not run")
    assert rec.url == URL_PREFIX + rec.folder
    assert history(on_cfg)["published"][0]["package"] == "mace"


def test_blocked_has_no_url_and_is_an_attempt(on_cfg, digest, result):
    fake = FakeActions(outcome=("blocked", "leak scan blocked the build"))
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.url) == ("blocked", "")
    data = json.loads((digest / "build.json").read_text(encoding="utf-8"))
    assert data["reason"] == "leak scan blocked the build"
    assert history(on_cfg)["published"] == []
    assert history(on_cfg)["attempts"] == [
        {"package": "mace", "status": "blocked", "reason": "leak scan blocked the build"}
    ]


def test_failed_outcome(on_cfg, digest, result):
    rec = go(on_cfg, digest, result, actions=FakeActions(outcome=("failed", "build job failed")))
    assert (rec.status, rec.reason) == ("failed", "build job failed")
    assert history(on_cfg)["attempts"][0]["status"] == "failed"


def test_dispatch_error_fails_with_the_fixed_phrase(on_cfg, digest, result):
    fake = FakeActions(dispatch_exc=ActionsError("could not start the workflow"))
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("failed", "could not start the workflow")
    assert rec.run_id is None
    assert "outcome" not in fake.names()
    assert records(on_cfg)["status"] == "failed"


def test_building_when_the_run_outlasts_the_limit(on_cfg, digest, result):
    fake = FakeActions(state="building")
    rec = go(on_cfg, digest, result, actions=fake)
    assert rec.status == "building" and rec.run_id == 77 and rec.folder and rec.url == ""
    assert "outcome" not in fake.names()
    assert records(on_cfg)["status"] == "building" and records(on_cfg)["run_id"] == 77
    assert json.loads((digest / "build.json").read_text("utf-8"))["run_id"] == 77
    assert history(on_cfg) == {"published": [], "attempts": []}


def test_building_when_github_cannot_be_reached(on_cfg, digest, result):
    fake = FakeActions(wait_exc=ActionsError("could not reach GitHub"))
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason, rec.run_id) == ("building", "could not reach GitHub", 77)
    assert history(on_cfg) == {"published": [], "attempts": []}


def test_building_record_is_written_before_waiting(on_cfg, digest, result):
    seen = {}

    class Spy(FakeActions):
        def wait_run(self, cfg, run_id, limit_s):
            seen["record"] = records(cfg)
            return super().wait_run(cfg, run_id, limit_s)

    go(on_cfg, digest, result, actions=Spy())
    assert seen["record"]["status"] == "building" and seen["record"]["run_id"] == 77


def test_building_does_not_count_as_published_today(on_cfg, digest, result):
    go(on_cfg, digest, result, actions=FakeActions(state="building"))
    assert history(on_cfg)["published"] == []
    on_cfg.builds_dir.joinpath("history.json").write_text(
        json.dumps(
            {
                "published": [{"package": "x", "folder": "2026-11-21_x_y", "url": "u"}],
                "attempts": [],
            }
        ),
        encoding="utf-8",
    )
    rec = go(on_cfg, digest, result)
    assert (rec.status, rec.reason) == ("skipped", "already published today")


def test_a_running_build_blocks_a_second_one(on_cfg, digest, result, tmp_path):
    go(on_cfg, digest, result, actions=FakeActions(state="building"))
    second = tmp_path / "digests" / "2026-11-21-2"
    second.mkdir()
    fake = FakeActions()
    rec = go(on_cfg, second, {"items": [item(code_url="https://github.com/o/other")]}, actions=fake)
    assert (rec.status, rec.reason) == ("skipped", "a build is still running")
    assert fake.calls == []
    assert records(on_cfg)["status"] == "building"  # the skip did not hide the running build
    assert json.loads((digest / "build.json").read_text("utf-8"))["status"] == "building"


def test_skip_disabled_and_no_repo(cfg, digest, result):
    assert go(cfg, digest, result).reason == "builds disabled"
    cfg.builds.enabled = True
    assert go(cfg, digest, result).reason == "no target repo"


def test_no_candidate(on_cfg, digest):
    fake = FakeActions()
    rec = go(on_cfg, digest, {"items": []}, actions=fake)
    assert rec.status == "skipped" and fake.calls == []


def test_one_published_build_per_day(on_cfg, digest, result, tmp_path):
    assert go(on_cfg, digest, result).status == "published"
    second = tmp_path / "digests" / "2026-11-21-2"
    second.mkdir()
    rec = go(on_cfg, second, {"items": [item(code_url="https://github.com/o/other")]})
    assert (rec.status, rec.reason) == ("skipped", "already published today")
    kept = records(on_cfg)
    assert kept["status"] == "published" and kept["url"]
    assert json.loads((second / "build.json").read_text("utf-8"))["status"] == "skipped"


def test_corrupt_history_skips(on_cfg, digest, result):
    on_cfg.builds_dir.mkdir(parents=True, exist_ok=True)
    (on_cfg.builds_dir / "history.json").write_text("{nope", encoding="utf-8")
    fake = FakeActions()
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("skipped", "build history file is corrupt")
    assert fake.calls == []


def test_missing_prompt_template_fails(on_cfg, digest, result):
    (on_cfg.root / "prompts" / "build_task.md").unlink()
    fake = FakeActions()
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("failed", "could not prepare the build prompt")
    assert fake.calls == []


def test_field_profile_comes_from_committed_file(on_cfg, digest, result, tmp_path):
    other = tmp_path / "private_profile.md"
    other.write_text("PRIVATE-PROFILE-TEXT", encoding="utf-8")
    on_cfg.field_profile = other
    fake = FakeActions()
    go(on_cfg, digest, result, actions=fake)
    assert "PRIVATE-PROFILE-TEXT" not in fake.calls[1][2]
    assert "COMMITTED-PROFILE-LINE" in fake.calls[1][2]


def test_committed_profile_reaches_prompt_even_with_crlf_checkout(on_cfg, digest, result):
    profile = on_cfg.root / "config" / "field_profile.md"
    profile.write_bytes(PROFILE.replace("\n", "\r\n").encode("utf-8"))
    fake = FakeActions()
    assert go(on_cfg, digest, result, actions=fake).status == "published"
    assert "COMMITTED-PROFILE-LINE" in fake.calls[1][2]


def test_uncommitted_profile_skips_build(on_cfg, digest, result):
    profile = on_cfg.root / "config" / "field_profile.md"
    profile.write_text(PROFILE + "From the CV: PRIVATE-CV-TEXT\n", encoding="utf-8")
    fake = FakeActions()
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("skipped", "field profile has uncommitted changes")
    assert fake.calls == []


def test_profile_not_committed_skips_build(on_cfg, digest, result, tmp_path):
    bare = tmp_path / "not-a-repo"
    (bare / "config").mkdir(parents=True)
    (bare / "config" / "field_profile.md").write_text(PROFILE, encoding="utf-8")
    on_cfg.root = bare
    rec = go(on_cfg, digest, result)
    assert (rec.status, rec.reason) == ("skipped", "field profile not committed")
    on_cfg.root = tmp_path / "repo"
    git("rm", "-q", "--cached", "config/field_profile.md", cwd=on_cfg.root)
    git("-c", "user.name=t", "-c", "user.email=t@x.y", "commit", "-q", "-m", "x", cwd=on_cfg.root)
    rec = go(on_cfg, digest, result)
    assert (rec.status, rec.reason) == ("skipped", "field profile not committed")


# ---- sync_builds -------------------------------------------------------------------------------
def start_building(cfg, digest, result, run_id=77):
    return go(cfg, digest, result, actions=FakeActions(state="building", run_id=run_id))


def test_sync_finishes_a_building_record_and_history(on_cfg, result):
    digest = on_cfg.digests_dir / "2026-11-21"
    digest.mkdir(parents=True)
    built = start_building(on_cfg, digest, result)
    fake = FakeActions(state="success")
    done = sync_builds(on_cfg, actions=fake, log=lambda *_: None)
    assert [r.status for r in done] == ["published"]
    assert fake.calls[0] == ("wait_run", 77, 0)  # one poll, no waiting
    assert fake.calls[1] == ("outcome", 77, built.folder)
    rec = records(on_cfg)
    assert rec["status"] == "published" and rec["url"] == URL_PREFIX + built.folder
    assert json.loads((digest / "build.json").read_text("utf-8")) == rec
    assert history(on_cfg)["published"] == [
        {"package": "mace", "folder": built.folder, "url": rec["url"]}
    ]


def test_sync_records_a_failed_run_as_an_attempt(on_cfg, digest, result):
    start_building(on_cfg, digest, result)
    fake = FakeActions(outcome=("failed", "build job failed"))
    sync_builds(on_cfg, actions=fake, log=lambda *_: None)
    assert records(on_cfg)["status"] == "failed" and records(on_cfg)["reason"] == "build job failed"
    assert history(on_cfg)["attempts"][0]["status"] == "failed"


def test_sync_leaves_a_run_that_is_still_going(on_cfg, digest, result):
    start_building(on_cfg, digest, result)
    fake = FakeActions(state="building")
    assert sync_builds(on_cfg, actions=fake, log=lambda *_: None) == []
    assert "outcome" not in fake.names() and records(on_cfg)["status"] == "building"


def test_sync_leaves_the_record_when_github_is_unreachable(on_cfg, digest, result):
    start_building(on_cfg, digest, result)
    fake = FakeActions(wait_exc=ActionsError("could not reach GitHub"))
    assert sync_builds(on_cfg, actions=fake, log=lambda *_: None) == []
    assert records(on_cfg)["status"] == "building"


def test_sync_ignores_finished_and_foreign_records(on_cfg, digest, result):
    go(on_cfg, digest, result)  # published
    rdir = on_cfg.builds_dir / "records"
    (rdir / "2026-11-20.json").write_text(json.dumps({"day": "d", "status": "failed"}), "utf-8")
    (rdir / "2026-11-19.json").write_text("{nope", encoding="utf-8")
    (rdir / "2026-11-18.json").write_text(json.dumps({"status": "building"}), "utf-8")  # no run_id
    fake = FakeActions()
    assert sync_builds(on_cfg, actions=fake, log=lambda *_: None) == []
    assert fake.calls == []


def test_sync_with_no_records_dir(cfg):
    assert sync_builds(cfg, actions=FakeActions(), log=lambda *_: None) == []


# ---- prompt ------------------------------------------------------------------------------------
def test_render_prompt_braces_cannot_inject():
    out = render_prompt(
        "A {{ITEM_JSON}} B {{FIELD_PROFILE}} {x}",
        "2026-11-21",
        {"title": "{{FIELD_PROFILE}} {day} {0}"},
        "prof",
        hardware="",
    )
    assert out.count("prof") == 1 and "{{FIELD_PROFILE}} {day} {0}" in out
    assert "{x}" in out


def test_template_requirements():
    from radar.config import REPO_ROOT

    text = (REPO_ROOT / "prompts" / "build_task.md").read_text(encoding="utf-8")
    for needle in ("output/", "BUILD_LOG.md", "real output", "requirements.txt"):
        assert needle in text
    for gone in ("/work", "test_demo.py", "Docker", "proxy", "CPU only"):
        assert gone not in text
    assert run_mod.TEMPLATE_RE.findall(text) == ["DAY", "FIELD_PROFILE", "ITEM_JSON", "HARDWARE"]
    assert "\n{{HARDWARE}}\n" in text


def test_render_prompt_fills_hardware():
    out = render_prompt(
        "Rules:\n{{HARDWARE}}\n{{ITEM_JSON}}",
        "2026-11-21",
        {"title": "{{HARDWARE}} {{DAY}}"},
        "prof",
        hardware="- Use CPU only. No GPU, no CUDA.",
    )
    assert out.startswith("Rules:\n- Use CPU only. No GPU, no CUDA.\n")
    assert "{{HARDWARE}} {{DAY}}" in out and out.count("Use CPU only") == 1


def test_actions_build_prompt_says_cpu_only(on_cfg, digest, result):
    fake = FakeActions()
    go(on_cfg, digest, result, actions=fake)
    prompt = next(c[2] for c in fake.calls if c[0] == "dispatch")
    assert "Use CPU only. No GPU, no CUDA." in prompt and "{{HARDWARE}}" not in prompt


def test_prompt_asks_for_notebook():
    from radar.config import REPO_ROOT

    text = (REPO_ROOT / "prompts" / "build_task.md").read_text(encoding="utf-8")
    for needle in (
        "demo.ipynb",
        "Executive summary",
        "papermill",
        "ipykernel",
        "under 10 minutes",
        "1 MB",
        "python3",
        "relative",
        "%pip",
    ):
        assert needle in text
    assert "/tmp" in text
    assert "relevance" not in text and "post_ids" not in text


def test_prompt_sends_venvs_and_clones_to_tmp():
    from radar.config import REPO_ROOT

    text = (REPO_ROOT / "prompts" / "build_task.md").read_text(encoding="utf-8")
    assert "virtual environments" in text and "/tmp" in text


def test_run_not_found_is_failed_without_a_history_attempt(on_cfg, digest, result):
    fake = FakeActions(find_exc=ActionsError("could not find the workflow run"))
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("failed", "workflow started but run not found")
    assert records(on_cfg)["reason"] == "workflow started but run not found"
    assert history(on_cfg) == {"published": [], "attempts": []}


def test_sync_keeps_building_when_the_run_cannot_be_read(on_cfg, digest, result):
    start_building(on_cfg, digest, result)
    fake = FakeActions(outcome=("failed", "could not read the workflow run"))
    assert sync_builds(on_cfg, actions=fake, log=lambda *_: None) == []
    assert records(on_cfg)["status"] == "building"
    assert history(on_cfg) == {"published": [], "attempts": []}


def test_building_record_is_written_for_a_string_digest_folder(on_cfg, digest, result):
    rec = go(on_cfg, str(digest), result, actions=FakeActions(state="building"))
    assert rec.status == "building"
    assert json.loads((digest / "build.json").read_text("utf-8"))["status"] == "building"


# ---- preflight and outgoing prompt guards ------------------------------------------------------
def commit_profile(root, text):
    (root / "config" / "field_profile.md").write_bytes(text.encode("utf-8"))
    git("add", "config/field_profile.md", cwd=root)
    git("-c", "user.name=t", "-c", "user.email=t@x.y", "commit", "-q", "-m", "p2", cwd=root)


def test_missing_token_secret_skips_before_dispatch(on_cfg, digest, result):
    fake = FakeActions(secrets={"OTHER"})
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("skipped", "subscription token secret not set in the repo")
    assert fake.names() == ["secret_names"] and fake.calls[0][1] == "owner/daily"
    assert history(on_cfg) == {"published": [], "attempts": []}


def test_unreadable_secret_list_skips_before_dispatch(on_cfg, digest, result):
    fake = FakeActions(secrets=None)
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("skipped", "could not check the repo secrets")
    assert "dispatch" not in fake.names()


@pytest.mark.parametrize(
    "text",
    [
        "Contact zed-private-marker for details",
        "see C:" + chr(92) + "Users" + chr(92) + "someone" + chr(92) + "notes",
        "token sk-ant-api03-" + "Zq9k3Lm2Xy7" * 4,
    ],
    ids=["marker", "local-path", "key"],
)
def test_prompt_with_personal_information_is_not_sent(on_cfg, digest, result, monkeypatch, text):
    monkeypatch.setenv("RADAR_PRIVATE_MARKERS", "zed-private-marker")
    commit_profile(on_cfg.root, PROFILE + text + "\n")
    fake = FakeActions()
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("skipped", "build prompt contains personal information")
    assert fake.calls == []
    assert text not in json.dumps(records(on_cfg))


def test_high_entropy_text_in_the_prompt_is_not_a_leak(on_cfg, digest, result):
    blob = "aZ3kQ9xLm2Vb7NpR4tYu8WcEd5HgJf1S"
    commit_profile(on_cfg.root, PROFILE + "hash " + blob + "\n")
    fake = FakeActions()
    assert go(on_cfg, digest, result, actions=fake).status == "published"
    assert blob in fake.calls[1][2]


def test_overlong_prompt_is_not_sent(on_cfg, digest, result):
    commit_profile(on_cfg.root, PROFILE + "word " * 13000)
    fake = FakeActions()
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("skipped", "build prompt too long")
    assert fake.calls == []


# ---- retry and vanished runs -------------------------------------------------------------------
def test_retry_redispatches_over_a_building_record(on_cfg, digest, result):
    go(on_cfg, digest, result, actions=FakeActions(state="building", run_id=77))
    fake = FakeActions(run_id=88)
    assert go(on_cfg, digest, result, actions=fake).reason == "a build is still running"
    rec = go(on_cfg, digest, result, actions=fake, retry=True)
    assert rec.status == "published" and rec.run_id == 88
    assert "dispatch" in fake.names()
    assert records(on_cfg)["run_id"] == 88


def test_sync_marks_a_vanished_run_failed(on_cfg, result):
    digest = on_cfg.digests_dir / "2026-11-21"
    digest.mkdir(parents=True)
    start_building(on_cfg, digest, result)
    fake = FakeActions(wait_exc=ActionsError("workflow run no longer exists"))
    done = sync_builds(on_cfg, actions=fake, log=lambda *_: None)
    assert [(r.status, r.reason) for r in done] == [("failed", "workflow run no longer exists")]
    assert records(on_cfg)["status"] == "failed"
    assert json.loads((digest / "build.json").read_text("utf-8"))["status"] == "failed"
    assert history(on_cfg)["attempts"][0]["status"] == "failed"


def test_a_run_that_vanishes_while_waiting_is_failed(on_cfg, digest, result):
    fake = FakeActions(wait_exc=ActionsError("workflow run no longer exists"))
    rec = go(on_cfg, digest, result, actions=fake)
    assert (rec.status, rec.reason) == ("failed", "workflow run no longer exists")


def test_a_finished_run_with_an_unreadable_result_stays_building(on_cfg, digest, result):
    fake = FakeActions(outcome=("building", "could not read the workflow run"))
    rec = go(on_cfg, digest, result, actions=fake)
    assert rec.status == "building" and rec.run_id == 77
    done = sync_builds(on_cfg, actions=fake, log=lambda *_: None)
    assert done == [] and records(on_cfg)["status"] == "building"


# ---- local runner ------------------------------------------------------------------------------
class FakeLocal:
    """Stands in for the local-build steps (docker, Ollama, keyring, runner, publish)."""

    def __init__(
        self,
        *,
        docker=True,
        image=True,
        token="tok",
        model=True,
        run=("ready", ""),
        run_exc=None,
        kit=True,
        push_exc=None,
        dispatch_exc=None,
        find_exc=None,
        publish=(88, "published", ""),
        events=None,
        build_exc=None,
        publish_workflow=True,
        publish_workflow_exc=None,
    ):
        self.docker, self.image, self.token, self.model = docker, image, token, model
        self.run, self.run_exc, self.kit, self.push_exc = run, run_exc, kit, push_exc
        self.dispatch_exc, self.find_exc = dispatch_exc, find_exc
        self.publish = publish
        self.build_exc = build_exc
        self.publish_workflow, self.publish_workflow_exc = publish_workflow, publish_workflow_exc
        self.calls = []
        self.events = events if events is not None else []

    def available(self):
        self.calls.append(("available",))
        return self.docker

    def image_present(self):
        self.calls.append(("image_present",))
        return self.image

    def build_image(self):
        self.calls.append(("build_image",))
        if self.build_exc:
            raise self.build_exc

    def prune_images(self):
        self.calls.append(("prune_images",))

    def publish_workflow_installed(self, cfg):
        self.calls.append(("publish_workflow_installed",))
        if self.publish_workflow_exc:
            raise self.publish_workflow_exc
        return self.publish_workflow

    def get_token(self):
        self.calls.append(("get_token",))
        if isinstance(self.token, Exception):
            raise self.token
        return self.token

    def model_present(self, cfg, name):
        self.calls.append(("model_present", name))
        return self.model

    def run_local(self, cfg, folder, prompt, hardware, *, log):
        self.calls.append(("run_local", folder, prompt, hardware))
        self.events.append(("record at run_local", records(cfg)))
        scratch = run_mod.scratch_dir(cfg, folder)
        (scratch / "work").mkdir(parents=True)
        (scratch / "work" / "demo.py").write_text("print(1)\n", encoding="utf-8")
        if self.run_exc:
            raise self.run_exc
        return self.run

    def prepare_kit(self, cfg, scratch):
        self.calls.append(("prepare_kit", scratch))
        return object() if self.kit else None

    def push_incoming(self, cfg, folder, kit):
        self.calls.append(("push_incoming", folder))
        self.events.append("push")
        if self.push_exc:
            raise self.push_exc
        return SHA

    def start_publish(self, cfg, folder, sha):
        self.calls.append(("start_publish", folder, sha))
        if self.dispatch_exc:
            raise self.dispatch_exc

    def find_publish_run(self, cfg, folder, since):
        self.calls.append(("find_publish_run", folder))
        if self.find_exc:
            raise self.find_exc
        return self.publish[0]

    def wait_publish(self, cfg, folder, run_id):
        self.calls.append(("wait_publish", folder, run_id))
        self.events.append(("record at wait", records(cfg)))
        return self.publish[1:]

    def delete_incoming(self, cfg, folder):
        self.calls.append(("delete_incoming", folder))
        return True

    def remove_leftovers(self):
        self.calls.append(("remove_leftovers",))
        return 0

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def local_cfg(on_cfg):
    on_cfg.builds.runner = "local"
    return on_cfg


def go_local(cfg, digest, result, local, **kw):
    kw.setdefault("log", lambda *_: None)
    return go(cfg, digest, result, local=local, **kw)


def scratch_root(cfg):
    return cfg.builds_dir / "scratch"


def leftover_scratch(cfg):
    root = scratch_root(cfg)
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


@pytest.mark.parametrize(
    ("fake", "reason", "called"),
    [
        (FakeLocal(docker=False), "Docker is not running", ["available"]),
        (
            FakeLocal(image=False, build_exc=RuntimeError("could not build the image")),
            "build image missing",
            ["available", "image_present", "build_image"],
        ),
        (FakeLocal(token=None), "Claude token not stored", ["available", "image_present"]),
        (FakeLocal(token="  "), "Claude token not stored", ["available", "image_present"]),
        (
            FakeLocal(token=RuntimeError("keyring backend")),
            "Claude token not stored",
            ["available", "image_present"],
        ),
    ],
)
def test_docker_down_skips_before_claude(local_cfg, digest, result, fake, reason, called):
    fake_actions = FakeActions()
    rec = go_local(local_cfg, digest, result, fake, actions=fake_actions)
    assert (rec.status, rec.reason) == ("skipped", reason)
    assert fake.names()[: len(called)] == called
    assert "run_local" not in fake.names() and "push_incoming" not in fake.names()
    assert fake_actions.calls == []  # nothing reaches GitHub on a local day
    data = json.loads((digest / "build.json").read_text("utf-8"))
    assert (data["status"], data["reason"], data["runner"]) == ("skipped", reason, "local")
    assert history(local_cfg) == {"published": [], "attempts": []}


def test_missing_image_is_built_then_pruned(local_cfg, digest, result):
    events = []
    fake = FakeLocal(image=False, events=events)
    logs = []
    rec = go_local(local_cfg, digest, result, fake, log=logs.append)
    assert rec.status == "published"
    names = fake.names()
    assert names[:5] == ["available", "image_present", "build_image", "prune_images", "get_token"]
    assert names.index("prune_images") < names.index("run_local")
    assert "builds: phase image" in logs


def test_publish_workflow_missing_skips_before_the_build(local_cfg, digest, result):
    fake = FakeLocal(publish_workflow=False)
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason) == ("skipped", "publish workflow missing")
    assert fake.names()[-1] == "publish_workflow_installed"
    assert "run_local" not in fake.names() and "push_incoming" not in fake.names()
    assert records(local_cfg)["status"] == "skipped"


def test_publish_workflow_check_that_raises_skips(local_cfg, digest, result):
    fake = FakeLocal(publish_workflow_exc=RuntimeError("gh unreachable"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason) == ("skipped", "publish workflow missing")
    assert "run_local" not in fake.names()


@pytest.mark.parametrize(
    ("hardware", "model"), [("llm", "radar-demo"), ("gpu+llm", "radar-demo-small")]
)
def test_llm_day_without_model_skips(local_cfg, digest, hardware, model):
    fake = FakeLocal(model=False)
    rec = go_local(local_cfg, digest, {"items": [item(hardware=hardware)]}, fake)
    assert (rec.status, rec.reason) == ("skipped", "demo model not available")
    assert ("model_present", model) in fake.calls
    assert fake.names()[:3] == ["available", "image_present", "get_token"]
    assert "run_local" not in fake.names()


def test_gpu_day_does_not_need_model(local_cfg, digest):
    fake = FakeLocal(model=False)
    rec = go_local(local_cfg, digest, {"items": [item(hardware="gpu")]}, fake)
    assert rec.status == "published"
    assert "model_present" not in fake.names()
    run = next(c for c in fake.calls if c[0] == "run_local")
    assert run[3] == "gpu"
    assert run_mod.hardware_block("gpu", local_cfg) in run[2]


def test_llm_day_with_model_runs(local_cfg, digest):
    fake = FakeLocal()
    rec = go_local(local_cfg, digest, {"items": [item(hardware="llm")]}, fake)
    assert rec.status == "published"
    assert ("model_present", "radar-demo") in fake.calls


def test_local_publish_records_runner_and_url(local_cfg, digest, result):
    events = []
    fake = FakeLocal(events=events)
    logs = []
    rec = go_local(
        local_cfg, digest, result, fake, log=lambda m: logs.append(m) or events.append(m)
    )
    assert (rec.status, rec.run_id, rec.runner) == ("published", 88, "local")
    assert rec.url == actions_module.url(local_cfg, rec.folder)
    data = records(local_cfg)
    assert (data["status"], data["runner"], data["url"]) == ("published", "local", rec.url)
    assert json.loads((digest / "build.json").read_text("utf-8")) == data
    assert history(local_cfg)["published"] == [
        {"package": "mace", "folder": rec.folder, "url": rec.url}
    ]
    assert fake.names() == [
        "available",
        "image_present",
        "get_token",
        "publish_workflow_installed",
        "run_local",
        "prepare_kit",
        "push_incoming",
        "start_publish",
        "find_publish_run",
        "wait_publish",
    ]
    assert ("start_publish", rec.folder, SHA) in fake.calls
    assert "delete_incoming" not in fake.names()
    assert fake.calls[5][1] == run_mod.scratch_dir(local_cfg, rec.folder)
    # the building record was on disk before the build started
    building = next(e[1] for e in events if isinstance(e, tuple))
    assert (building["status"], building["runner"], building["run_id"]) == (
        "building",
        "local",
        None,
    )
    assert events.index("builds: phase publish") < events.index("push")
    assert leftover_scratch(local_cfg) == []


def test_local_did_not_run_keeps_url(local_cfg, digest, result):
    fake = FakeLocal(publish=(88, "did_not_run", "build did not run"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason) == ("did_not_run", "build did not run")
    assert rec.url == actions_module.url(local_cfg, rec.folder)


def test_leak_scan_blocks_before_push(local_cfg, digest, result):
    fake = FakeLocal(kit=False)
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason, rec.url) == ("blocked", "leak scan blocked the build", "")
    assert "push_incoming" not in fake.names() and "wait_publish" not in fake.names()
    assert "delete_incoming" not in fake.names()
    assert records(local_cfg)["runner"] == "local"
    assert history(local_cfg)["attempts"][0]["status"] == "blocked"
    assert leftover_scratch(local_cfg) == []


@pytest.mark.parametrize(
    "outcome", [("failed", "build hit the time limit"), ("blocked", "token tripwire")]
)
def test_local_failed_or_blocked_build_is_recorded(local_cfg, digest, result, outcome):
    fake = FakeLocal(run=outcome)
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason, rec.url, rec.run_id) == (*outcome, "", None)
    assert "prepare_kit" not in fake.names()
    assert "push_incoming" not in fake.names() and "delete_incoming" not in fake.names()
    assert records(local_cfg)["status"] == outcome[0]
    assert leftover_scratch(local_cfg) == []


def test_push_error_is_a_fixed_phrase(local_cfg, digest, result):
    fake = FakeLocal(push_exc=ActionsError("push failed"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason) == ("failed", "push failed")
    assert "wait_publish" not in fake.names()
    assert "delete_incoming" not in fake.names()  # nothing was pushed
    assert leftover_scratch(local_cfg) == []


def test_publish_failure_keeps_the_run_id(local_cfg, digest, result):
    fake = FakeLocal(publish=(88, "failed", "workflow cancelled"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason, rec.run_id, rec.url) == (
        "failed",
        "workflow cancelled",
        88,
        "",
    )
    assert fake.names().count("delete_incoming") == 1


def test_dispatch_failure_deletes_the_incoming_branch(local_cfg, digest, result):
    fake = FakeLocal(dispatch_exc=ActionsError("could not start the publish workflow"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason, rec.run_id) == (
        "failed",
        "could not start the publish workflow",
        None,
    )
    assert "find_publish_run" not in fake.names() and "wait_publish" not in fake.names()
    assert fake.names().count("delete_incoming") == 1
    assert history(local_cfg)["attempts"][0]["status"] == "failed"


def test_publish_run_never_found_deletes_the_incoming_branch(local_cfg, digest, result):
    fake = FakeLocal(find_exc=ActionsError("could not find the workflow run"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason, rec.run_id) == (
        "failed",
        "could not find the workflow run",
        None,
    )
    assert "wait_publish" not in fake.names()
    assert fake.names().count("delete_incoming") == 1


def test_crash_after_push_deletes_the_incoming_branch(local_cfg, digest, result):
    fake = FakeLocal()

    def boom(*a, **k):
        raise RuntimeError("publish crashed")

    fake.wait_publish = boom
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason) == ("failed", "local build failed")
    assert fake.names().count("delete_incoming") == 1


def test_building_record_has_the_run_id_before_the_wait(local_cfg, digest, result):
    events = []
    rec = go_local(local_cfg, digest, result, FakeLocal(events=events))
    assert rec.status == "published"
    seen = next(e[1] for e in events if isinstance(e, tuple) and e[0] == "record at wait")
    assert (seen["status"], seen["run_id"], seen["runner"]) == ("building", 88, "local")
    started = next(e[1] for e in events if isinstance(e, tuple) and e[0] == "record at run_local")
    assert seen["started"] == started["started"] != ""


@pytest.mark.parametrize("where", ["run_local", "prepare_kit", "push_incoming", "wait_publish"])
def test_any_local_crash_is_contained(local_cfg, digest, result, where):
    fake = FakeLocal()
    make_scratch = fake.run_local

    def boom(*a, **k):
        if where == "run_local":
            make_scratch(*a, **k)
        raise AttributeError("odd reply with C:/Users/secret/path")

    setattr(fake, where, boom)
    logs = []
    rec = go_local(local_cfg, digest, result, fake, log=logs.append)
    assert (rec.status, rec.reason) == ("failed", "local build failed")
    assert "secret" not in json.dumps(records(local_cfg)) and not any("secret" in m for m in logs)
    assert leftover_scratch(local_cfg) == []


def test_stale_local_building_marked_interrupted(local_cfg, digest, result, tmp_path):
    rdir = local_cfg.builds_dir / "records"
    rdir.mkdir(parents=True)
    stale_folder = "2026-11-20_ase_old-task"
    stale = {
        "day": "2026-11-20",
        "status": "building",
        "package": "ase",
        "folder": stale_folder,
        "url": "",
        "reason": "",
        "seconds": 0,
        "run_id": None,
        "runner": "local",
    }
    (rdir / "2026-11-20.json").write_text(json.dumps(stale), "utf-8")
    old_digest = local_cfg.digests_dir / "2026-11-20"
    old_digest.mkdir(parents=True)
    (old_digest / "build.json").write_text(json.dumps(stale), "utf-8")
    old_scratch = run_mod.scratch_dir(local_cfg, stale_folder)
    (old_scratch / "work").mkdir(parents=True)
    # an Actions build of an earlier day still running is sync's business, not this one's
    actions_building = {**stale, "day": "2026-11-19", "run_id": 5, "runner": "actions"}
    (rdir / "2026-11-19.json").write_text(json.dumps(actions_building), "utf-8")

    fake = FakeLocal()
    rec = go_local(local_cfg, digest, result, fake)
    assert rec.status == "published"
    old = records(local_cfg, "2026-11-20")
    assert (old["status"], old["reason"], old["runner"]) == (
        "failed",
        "build was interrupted",
        "local",
    )
    assert json.loads((old_digest / "build.json").read_text("utf-8")) == old
    assert fake.names().count("remove_leftovers") == 1
    assert fake.names().index("remove_leftovers") < fake.names().index("run_local")
    assert records(local_cfg, "2026-11-19") == actions_building
    assert leftover_scratch(local_cfg) == []
    assert history(local_cfg)["attempts"] == [
        {"package": "ase", "status": "failed", "reason": "build was interrupted"}
    ]


def test_no_stale_record_no_leftover_cleanup(local_cfg, digest, result):
    fake = FakeLocal()
    go_local(local_cfg, digest, result, fake)
    assert "remove_leftovers" not in fake.names()


def test_phase_line_updates_the_building_record(local_cfg, digest, result):
    seen = []

    class PhaseLocal(FakeLocal):
        def run_local(self, cfg, folder, prompt, hardware, *, log):
            log("builds: phase review")
            seen.append(records(cfg))
            return super().run_local(cfg, folder, prompt, hardware, log=log)

    rec = go_local(local_cfg, digest, result, PhaseLocal())
    assert rec.status == "published"
    during = seen[0]
    assert during["phase"] == "review" and during["status"] == "building"
    assert during["runner"] == "local" and during["package"] == "mace"
    assert during["folder"] == rec.folder and during["started"]
    final = records(local_cfg)
    assert "phase" not in final and final["status"] == "published"
    assert "phase" not in json.loads((digest / "build.json").read_text("utf-8"))


def test_actions_runner_closes_a_stale_local_building_record(on_cfg, digest, result):
    rdir = on_cfg.builds_dir / "records"
    rdir.mkdir(parents=True)
    stale = {
        "day": "2026-11-20",
        "status": "building",
        "package": "ase",
        "folder": "2026-11-20_ase_old-task",
        "url": "",
        "reason": "",
        "seconds": 0,
        "run_id": None,
        "runner": "local",
    }
    (rdir / "2026-11-20.json").write_text(json.dumps(stale), "utf-8")
    fake_local = FakeLocal()
    rec = go(on_cfg, digest, result, local=fake_local)
    assert rec.status == "published" and rec.runner == "actions"
    old = records(on_cfg, "2026-11-20")
    assert (old["status"], old["reason"], old["runner"]) == (
        "failed",
        "build was interrupted",
        "local",
    )
    assert fake_local.names().count("remove_leftovers") == 1


def test_actions_runner_keeps_cpu_gate(on_cfg, digest):
    fake = FakeActions()
    fake_local = FakeLocal()
    rec = go(on_cfg, digest, {"items": [item(hardware="gpu")]}, actions=fake, local=fake_local)
    assert (rec.status, rec.reason) == ("skipped", NO_ITEM)
    assert fake.calls == [] and fake_local.calls == []


def test_actions_runner_never_touches_local(on_cfg, digest, result):
    fake_local = FakeLocal()
    rec = go(on_cfg, digest, result, local=fake_local)
    assert (rec.status, rec.runner) == ("published", "actions")
    assert fake_local.calls == []


def test_local_runner_needs_no_repo_secret(local_cfg, digest, result):
    fake = FakeActions(secrets=None)
    rec = go_local(local_cfg, digest, result, FakeLocal(), actions=fake)
    assert rec.status == "published" and fake.calls == []


def test_sync_skips_local_building_record(local_cfg, digest, result):
    rdir = local_cfg.builds_dir / "records"
    rdir.mkdir(parents=True)
    (rdir / "2026-11-20.json").write_text(
        json.dumps({"day": "2026-11-20", "status": "building", "runner": "local", "run_id": None}),
        "utf-8",
    )
    fake = FakeActions()
    assert sync_builds(local_cfg, actions=fake, log=lambda *_: None) == []
    assert fake.calls == []
    assert records(local_cfg, "2026-11-20")["status"] == "building"


def test_read_record_defaults_old_records_to_actions(on_cfg):
    rdir = on_cfg.builds_dir / "records"
    rdir.mkdir(parents=True)
    (rdir / "2026-11-20.json").write_text(
        json.dumps({"day": "2026-11-20", "status": "failed"}), "utf-8"
    )
    assert run_mod.read_record(on_cfg, "2026-11-20").runner == "actions"


# ---- local publish timeout, sync and the interrupted rule ----------------------------------------
def local_building(cfg, day, *, minutes_ago, run_id=None, folder=None):
    started = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes_ago)
    return {
        "day": day,
        "status": "building",
        "package": "ase",
        "folder": folder or f"{day}_ase_old-task",
        "url": "",
        "reason": "",
        "seconds": 0,
        "run_id": run_id,
        "runner": "local",
        "started": started.isoformat(),
    }


def put_record(cfg, data, digest_folder=None):
    rdir = cfg.builds_dir / "records"
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / f"{data['day']}.json").write_text(json.dumps(data), "utf-8")
    if digest_folder is not None:
        digest_folder.mkdir(parents=True, exist_ok=True)
        (digest_folder / "build.json").write_text(json.dumps(data), "utf-8")


def test_publish_timeout_with_a_run_stays_building(local_cfg, digest, result):
    fake = FakeLocal(publish=(88, "failed", "publish timed out"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.run_id, rec.runner, rec.url) == ("building", 88, "local", "")
    data = records(local_cfg)
    assert (data["status"], data["run_id"], data["runner"]) == ("building", 88, "local")
    assert json.loads((digest / "build.json").read_text("utf-8")) == data
    assert history(local_cfg) == {"published": [], "attempts": []}
    assert "delete_incoming" not in fake.names()  # the publish may still land
    assert leftover_scratch(local_cfg) == []


def test_publish_without_a_run_id_is_failed(local_cfg, digest, result):
    fake = FakeLocal(find_exc=ActionsError("could not find the workflow run"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason, rec.run_id) == (
        "failed",
        "could not find the workflow run",
        None,
    )


def test_sync_finishes_a_timed_out_local_publish(local_cfg, result):
    digest = local_cfg.digests_dir / "2026-11-21"
    digest.mkdir(parents=True)
    built = go_local(
        local_cfg, digest, result, FakeLocal(publish=(88, "failed", "publish timed out"))
    )
    fake = FakeActions(state="success")
    done = sync_builds(local_cfg, actions=fake, log=lambda *_: None)
    assert [(r.status, r.runner) for r in done] == [("published", "local")]
    assert fake.calls == [("wait_run", 88, 0), ("outcome", 88, built.folder)]
    rec = records(local_cfg)
    assert (rec["status"], rec["runner"], rec["run_id"]) == ("published", "local", 88)
    assert rec["url"] == actions_module.url(local_cfg, built.folder)
    assert json.loads((digest / "build.json").read_text("utf-8")) == rec
    assert history(local_cfg)["published"] == [
        {"package": "mace", "folder": built.folder, "url": rec["url"]}
    ]


def test_local_record_waiting_for_sync_is_not_interrupted(local_cfg, digest, result):
    old = local_building(local_cfg, "2026-11-20", minutes_ago=10_000, run_id=55)
    put_record(local_cfg, old)
    fake = FakeLocal()
    go_local(local_cfg, digest, result, fake)
    assert records(local_cfg, "2026-11-20") == old
    assert "remove_leftovers" not in fake.names()


def test_old_same_day_local_building_is_interrupted(local_cfg, digest, result, tmp_path):
    limit = run_mod.local_limit_min(local_cfg)
    old_digest = local_cfg.digests_dir / "2026-11-21-early"
    stale = local_building(local_cfg, "2026-11-21", minutes_ago=limit + 1)
    put_record(local_cfg, stale, old_digest)
    fake = FakeLocal()
    rec = go_local(local_cfg, digest, result, fake)
    assert rec.status == "published"  # not skipped as still running
    assert fake.names().index("remove_leftovers") < fake.names().index("run_local")
    marker = json.loads((old_digest / "build.json").read_text("utf-8"))
    assert (marker["status"], marker["reason"]) == ("failed", "build was interrupted")
    assert {"package": "ase", "status": "failed", "reason": "build was interrupted"} in history(
        local_cfg
    )["attempts"]


def test_recent_same_day_local_building_still_skips(local_cfg, digest, result):
    running = local_building(local_cfg, "2026-11-21", minutes_ago=5)
    put_record(local_cfg, running)
    fake = FakeLocal()
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason) == ("skipped", "a build is still running")
    assert fake.calls == []
    assert records(local_cfg) == running


def test_recent_local_building_of_an_earlier_day_is_left_alone(local_cfg, digest, result):
    running = local_building(local_cfg, "2026-11-20", minutes_ago=5)
    put_record(local_cfg, running)
    fake = FakeLocal()
    go_local(local_cfg, digest, result, fake)
    assert records(local_cfg, "2026-11-20") == running
    assert "remove_leftovers" not in fake.names()


def test_local_building_record_has_a_start_time(local_cfg, digest, result):
    events = []
    go_local(local_cfg, digest, result, FakeLocal(events=events))
    building = next(e[1] for e in events if isinstance(e, tuple))
    started = dt.datetime.fromisoformat(building["started"])
    assert abs((dt.datetime.now(dt.UTC) - started).total_seconds()) < 60
    assert "started" not in records(local_cfg)  # only a running build carries it


def test_local_limit_covers_build_and_publish(local_cfg):
    local_cfg.builds.time_limit_min = 90
    assert run_mod.local_limit_min(local_cfg) >= 90 + 20 + 10


@pytest.mark.parametrize(
    "reason",
    ["publish timed out", "could not reach GitHub", "could not read the workflow run"],
)
def test_publish_that_may_still_land_stays_building(local_cfg, digest, result, reason):
    fake = FakeLocal(publish=(88, "failed", reason))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.run_id, rec.runner) == ("building", 88, "local")
    assert records(local_cfg)["status"] == "building"
    assert history(local_cfg) == {"published": [], "attempts": []}
    assert "delete_incoming" not in fake.names()
    fake = FakeActions(state="success")
    done = sync_builds(local_cfg, actions=fake, log=lambda *_: None)
    assert [(r.status, r.runner, r.run_id) for r in done] == [("published", "local", 88)]
    assert records(local_cfg)["url"] == actions_module.url(local_cfg, rec.folder)


def test_publish_failure_that_cannot_land_stays_failed(local_cfg, digest, result):
    fake = FakeLocal(publish=(88, "failed", "publish step failed"))
    rec = go_local(local_cfg, digest, result, fake)
    assert (rec.status, rec.reason, rec.run_id) == ("failed", "publish step failed", 88)
    assert fake.names().count("delete_incoming") == 1


def test_preflight_crash_is_a_failed_local_build(local_cfg, digest, result):
    fake = FakeLocal()

    def boom():
        raise RuntimeError("docker exploded at C:/Users/secret")

    fake.available = boom
    logs = []
    rec = go_local(local_cfg, digest, result, fake, log=logs.append)
    assert (rec.status, rec.reason, rec.runner) == ("failed", "local build failed", "local")
    data = json.loads((digest / "build.json").read_text("utf-8"))
    assert (data["status"], data["reason"]) == ("failed", "local build failed")
    assert "run_local" not in fake.names()
    assert not any("secret" in m for m in logs)
