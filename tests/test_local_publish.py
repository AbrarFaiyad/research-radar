import datetime as dt
import json
import subprocess

import pytest

from radar.builds import actions, scan
from radar.builds.actions import ActionsError
from radar.builds.local import publish

FOLDER = "2026-12-01_numpy_array-basics"
SHA = "0123456789abcdef0123456789abcdef01234567"
NAME = "Fake Owner"
EMAIL = "1234+fakeowner@users.noreply.github.com"
SINCE = dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.UTC)


@pytest.fixture
def pcfg(cfg):
    cfg.builds.repo = "owner/daily"
    cfg.builds.git_name = NAME
    cfg.builds.git_email = EMAIL
    return cfg


def make_kit(root, body="print('hello')\n"):
    (root / "work").mkdir(parents=True)
    (root / "work" / "demo.py").write_text(body, encoding="utf-8")
    (root / "status.json").write_text(json.dumps({"ran": True}), encoding="utf-8")
    return root


def good_kit(pcfg, tmp_path, body="print('hello')\n"):
    kit = publish.prepare_kit(pcfg, make_kit(tmp_path / "s", body))
    assert kit is not None
    return kit


def done(code=0, out=b"", err=b""):
    return subprocess.CompletedProcess([], code, stdout=out, stderr=err)


class FakeGit:
    def __init__(self, fail_on=None, remote_has=False, err=b""):
        self.calls = []
        self.fail_on = fail_on
        self.remote_has = remote_has
        self.err = err

    def __call__(self, args, cwd, env):
        sub = [a for a in args if not a.startswith(("safe.directory", "core.", "user."))]
        self.calls.append((args, dict(env)))
        verb = next((a for a in args if a in VERBS), "")
        if verb == "ls-remote":
            return done(0 if self.remote_has else 2)
        if verb == self.fail_on:
            return done(1, err=self.err)
        if verb == "log":
            stamp = "1764583200 +0000"
            return done(out=f"{NAME}\n{EMAIL}\n{NAME}\n{EMAIL}\n{stamp}\n{stamp}\n".encode())
        if verb == "diff-tree":
            return done(
                out=b"incoming/status.json\nincoming/work/demo.py\n" if sub else b"",
            )
        if verb == "rev-parse":
            return done(out=f"{SHA}\n".encode())
        return done()

    def verbs(self):
        return [next((a for a in args if a in VERBS), "") for args, _ in self.calls]


VERBS = {
    "init",
    "remote",
    "ls-remote",
    "checkout",
    "add",
    "commit",
    "log",
    "diff-tree",
    "rev-parse",
    "push",
}


# ---------- leak_free ----------


def test_leak_free_passes_clean_kit(pcfg, tmp_path):
    assert publish.leak_free(pcfg, make_kit(tmp_path / "s"))


def test_leak_free_blocks_personal_marker(pcfg, tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_PRIVATE_MARKERS", "zebra-marker-xyz")
    kit = make_kit(tmp_path / "s", "# written by zebra-marker-xyz\n")
    assert not publish.leak_free(pcfg, kit)


def test_kit_with_a_profile_private_marker_is_blocked(pcfg, tmp_path):
    pcfg.profile.private_markers = ["quokka-marker-7731"]
    assert "quokka-marker-7731" in scan.personal_markers(pcfg)
    kit = make_kit(tmp_path / "s", "# notes: quokka-marker-7731\n")
    assert publish.prepare_kit(pcfg, kit) is None


def test_leak_free_blocks_secret_and_local_path(pcfg, tmp_path):
    assert not publish.leak_free(pcfg, make_kit(tmp_path / "a", "k = 'sk-ant-oat01-abc'\n"))
    assert not publish.leak_free(pcfg, make_kit(tmp_path / "b", "p = 'C:/Users/someone/x'\n"))


def test_leak_free_blocks_high_entropy_token(pcfg, tmp_path):
    kit = make_kit(tmp_path / "s", "t = 'aB3dE5gH7jK9mN1pQ3sT5vW7yZ8cF2hJ4'\n")
    assert not publish.leak_free(pcfg, kit)


def test_leak_free_blocks_tripwire_status(pcfg, tmp_path):
    kit = make_kit(tmp_path / "s")
    (kit / "status.json").write_text('{"ran": false, "blocked": true, "why": "key"}')
    assert not publish.leak_free(pcfg, kit)


def test_leak_free_blocks_unreadable_or_odd_kit(pcfg, tmp_path):
    assert not publish.leak_free(pcfg, tmp_path / "missing")
    kit = make_kit(tmp_path / "s")
    (kit / "work" / "bin.dat").write_bytes(b"\x00\x01")
    assert not publish.leak_free(pcfg, kit)


# ---------- push_incoming ----------


def test_push_incoming_branch_and_identity(pcfg, tmp_path):
    git = FakeGit()
    sha = publish.push_incoming(pcfg, FOLDER, good_kit(pcfg, tmp_path), git=git)
    assert sha == SHA and len(sha) == 40
    flat = [" ".join(a for a in args if not a.startswith(("-c",))) for args, _ in git.calls]
    assert any(f"checkout --quiet --orphan incoming/{FOLDER}" in f for f in flat)
    pushes = [args for args, _ in git.calls if "push" in args]
    assert len(pushes) == 1
    assert pushes[0][pushes[0].index("push") :] == [
        "push",
        "--quiet",
        "origin",
        f"HEAD:refs/heads/incoming/{FOLDER}",
    ]
    commit_args, commit_env = next((a, e) for a, e in git.calls if "commit" in a)
    assert commit_env["GIT_AUTHOR_NAME"] == commit_env["GIT_COMMITTER_NAME"] == NAME
    assert commit_env["GIT_AUTHOR_EMAIL"] == commit_env["GIT_COMMITTER_EMAIL"] == EMAIL
    assert f"user.name={NAME}" in commit_args and f"user.email={EMAIL}" in commit_args
    assert git.verbs().index("ls-remote") < git.verbs().index("checkout")
    assert not any("--force" in a or "-f" in a for a, _ in git.calls)
    assert not any("main" in a[-1] for a, _ in git.calls if "push" in a)


def runs_gh(*statuses):
    runs = [
        {"databaseId": i, "displayTitle": f"publish {FOLDER}", "status": st}
        for i, st in enumerate(statuses, 1)
    ]

    def gh(args, *, input=None, timeout=60):
        assert args[:2] == ["run", "list"]
        assert args[args.index("--workflow") + 1] == "incoming.yml"
        return done_s(runs)

    return gh


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting"])
def test_push_incoming_refuses_branch_with_active_run(pcfg, tmp_path, status):
    git = FakeGit(remote_has=True)
    with pytest.raises(ActionsError, match="an incoming branch for this build already exists"):
        publish.push_incoming(
            pcfg, FOLDER, good_kit(pcfg, tmp_path), git=git, gh=runs_gh("completed", status)
        )
    assert "push" not in git.verbs()


def test_push_incoming_refuses_when_runs_unreadable(pcfg, tmp_path):
    git = FakeGit(remote_has=True)

    def gh(args, *, input=None, timeout=60):
        return subprocess.CompletedProcess([], 1, stdout="", stderr="x")

    with pytest.raises(ActionsError, match="already exists"):
        publish.push_incoming(pcfg, FOLDER, good_kit(pcfg, tmp_path), git=git, gh=gh)
    assert "push" not in git.verbs()


def test_push_incoming_deletes_stale_branch_and_continues(pcfg, tmp_path):
    git = FakeGit(remote_has=True)
    publish.push_incoming(pcfg, FOLDER, good_kit(pcfg, tmp_path), git=git, gh=runs_gh("completed"))
    pushes = [a[a.index("push") :] for a, _ in git.calls if "push" in a]
    assert pushes == [
        ["push", "--quiet", "origin", "--delete", f"refs/heads/incoming/{FOLDER}"],
        ["push", "--quiet", "origin", f"HEAD:refs/heads/incoming/{FOLDER}"],
    ]
    assert not any("--force" in a for a, _ in git.calls)
    assert git.verbs().index("push") < git.verbs().index("checkout")


def test_push_incoming_deletes_stale_branch_with_no_runs(pcfg, tmp_path):
    git = FakeGit(remote_has=True)
    publish.push_incoming(pcfg, FOLDER, good_kit(pcfg, tmp_path), git=git, gh=runs_gh())
    assert git.verbs().count("push") == 2


@pytest.mark.parametrize(
    "bad", ["x", "2026-12-01_Numpy_task", "../2026-12-01_a_b", "2026-12-01_a_b/c"]
)
def test_push_incoming_validates_folder_before_git(pcfg, tmp_path, bad):
    git = FakeGit()
    with pytest.raises(ActionsError):
        publish.push_incoming(pcfg, bad, good_kit(pcfg, tmp_path), git=git)
    assert git.calls == []


@pytest.mark.parametrize("verb", ["init", "ls-remote", "checkout", "add", "commit", "push"])
def test_push_incoming_errors_are_fixed_phrases(pcfg, tmp_path, verb):
    leaked = b"fatal: C:/Users/secret/path sk-ant-oat01-zzz"
    kit = good_kit(pcfg, tmp_path)

    class Failing(FakeGit):
        def __call__(self, args, cwd, env):
            v = next((a for a in args if a in VERBS), "")
            if v == verb:
                return done(1, err=leaked)
            return super().__call__(args, cwd, env)

    with pytest.raises(ActionsError) as exc:
        publish.push_incoming(pcfg, FOLDER, kit, git=Failing())
    text = str(exc.value)
    assert text and "secret" not in text and "C:" not in text and "sk-ant" not in text
    assert str(tmp_path) not in text


def test_push_incoming_git_oserror_is_fixed_phrase(pcfg, tmp_path):
    def boom(args, cwd, env):
        raise OSError("C:/Users/secret/git.exe missing")

    with pytest.raises(ActionsError) as exc:
        publish.push_incoming(pcfg, FOLDER, good_kit(pcfg, tmp_path), git=boom)
    assert "secret" not in str(exc.value)


def test_push_incoming_needs_owner_identity(pcfg, tmp_path):
    pcfg.builds.git_email = "me@example.com"
    git = FakeGit()
    with pytest.raises(ActionsError, match="noreply"):
        publish.push_incoming(pcfg, FOLDER, good_kit(pcfg, tmp_path), git=git)
    assert git.calls == []


def test_push_incoming_end_to_end_against_bare_origin(pcfg, tmp_path):
    def sh(*args, cwd):
        return subprocess.run(
            ["git", "-c", "safe.directory=*", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    origin = tmp_path / "origin.git"
    sh("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    kit = good_kit(pcfg, tmp_path)
    sha = publish.push_incoming(pcfg, FOLDER, kit, remote_url=origin.as_posix())
    branch = f"incoming/{FOLDER}"
    assert sha == sh("rev-parse", branch, cwd=origin).strip() and len(sha) == 40
    names = sh("ls-tree", "-r", "--name-only", branch, cwd=origin).split()
    assert names == ["incoming/status.json", "incoming/work/demo.py"]
    assert sh("log", "-1", "--format=%an <%ae>", branch, cwd=origin).strip() == f"{NAME} <{EMAIL}>"
    assert sh("branch", "--list", cwd=origin).split() == [branch]  # main untouched
    with pytest.raises(ActionsError, match="already exists"):
        publish.push_incoming(
            pcfg, FOLDER, kit, remote_url=origin.as_posix(), gh=runs_gh("in_progress")
        )
    # a stale branch with no active run is replaced
    publish.push_incoming(pcfg, FOLDER, kit, remote_url=origin.as_posix(), gh=runs_gh("completed"))
    assert sh("branch", "--list", cwd=origin).split() == [branch]


def nb_with(outputs):
    cell = {"cell_type": "code", "metadata": {}, "source": ["1"], "outputs": outputs}
    return json.dumps({"cells": [cell], "metadata": {}, "nbformat": 4, "nbformat_minor": 5})


def test_html_output_with_path_never_reaches_the_push(pcfg, tmp_path):
    leaky = [
        {
            "output_type": "display_data",
            "metadata": {},
            "data": {"text/html": ["C:/Users/someone/secret sk-ant-oat01-abcdef"]},
        }
    ]
    kit = publish.prepare_kit(pcfg, make_kit(tmp_path / "s", ""))
    assert kit is not None
    (tmp_path / "s" / "work" / "demo.ipynb").write_text(nb_with(leaky), encoding="utf-8")
    kit = publish.prepare_kit(pcfg, tmp_path / "s")
    assert kit is not None  # the stripped output is not published, so it is not a leak
    blob = b"".join(kit.files.values())
    assert b"someone" not in blob and b"sk-ant" not in blob and b"text/html" not in blob
    assert b"build-banner" not in blob and b"did not finish" not in blob


def test_scanned_bytes_are_the_pushed_bytes(pcfg, tmp_path):
    kit = good_kit(pcfg, tmp_path)
    scratch = tmp_path / "s"
    assert kit.files["work/demo.py"] == (scratch / "work" / "demo.py").read_bytes()
    (scratch / "work" / "demo.py").write_text("p = 'C:/Users/someone/x'\n", encoding="utf-8")
    pushed = {}

    class Capture(FakeGit):
        def __call__(self, args, cwd, env):
            if args[-2:] == ["--", "incoming"]:
                pushed["demo"] = (cwd / "incoming" / "work" / "demo.py").read_bytes()
            return super().__call__(args, cwd, env)

    publish.push_incoming(pcfg, FOLDER, kit, git=Capture())
    assert pushed["demo"] == kit.files["work/demo.py"]  # the snapshot, not the changed file
    assert b"someone" not in pushed["demo"]


def png_with_text(text):
    import struct
    import zlib

    def chunk(kind, body):
        return (
            struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"tEXt", b"Comment\x00" + text)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def test_png_text_chunk_is_pushed_cleaned(pcfg, tmp_path):
    raw = png_with_text(b"C:/Users/someone/secret")
    make_kit(tmp_path / "s")
    (tmp_path / "s" / "work" / "plot.png").write_bytes(raw)
    kit = publish.prepare_kit(pcfg, tmp_path / "s")
    assert kit is not None
    data = kit.files["work/plot.png"]
    assert b"tEXt" not in data and b"someone" not in data and data.startswith(b"\x89PNG")


# ---------- wait_publish ----------


class FakeGh:
    def __init__(self, runs=None, view=None, jobs=None, result=None):
        self.runs = (
            runs
            if runs is not None
            else [
                {
                    "databaseId": 77,
                    "displayTitle": f"publish {FOLDER}",
                    "createdAt": "2026-12-01T10:00:30Z",
                }
            ]
        )
        self.view = view or {"status": "completed", "conclusion": "success"}
        self.jobs = jobs if jobs is not None else [{"name": "publish", "conclusion": "success"}]
        self.result = result
        self.calls = []

    def __call__(self, args, *, input=None, timeout=60):
        self.calls.append(list(args))
        if args[:2] == ["run", "list"]:
            return done_s(self.runs)
        if args[:2] == ["run", "view"]:
            if "status,conclusion,jobs" in args:
                return done_s({**self.view, "jobs": self.jobs})
            return done_s(self.view)
        if args[0] == "api":
            import base64

            body = self.result or {"status": "published", "folder": FOLDER, "run_id": 77}
            return done_s({"content": base64.b64encode(json.dumps(body).encode()).decode()})
        return subprocess.CompletedProcess([], 1, stdout="", stderr="no")


def done_s(obj):
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(obj), stderr="")


def wait(pcfg, gh):
    return publish.wait_publish(pcfg, FOLDER, 77, gh=gh, sleep=lambda s: None)


def find(pcfg, gh):
    return publish.find_run(pcfg, FOLDER, SINCE, gh=gh, sleep=lambda s: None)


def test_wait_publish_maps_outcomes(pcfg):
    assert wait(pcfg, FakeGh()) == ("published", "")

    ran = FakeGh(result={"status": "did_not_run", "folder": FOLDER, "run_id": 77})
    assert wait(pcfg, ran) == ("did_not_run", "build did not run")

    blocked = FakeGh(
        view={"status": "completed", "conclusion": "failure"},
        jobs=[
            {
                "name": "publish",
                "conclusion": "failure",
                "steps": [
                    {"name": "Scan and commit", "conclusion": "success"},
                    {"name": actions.SCAN_BLOCK_STEP, "conclusion": "failure"},
                ],
            }
        ],
    )
    assert wait(pcfg, blocked) == ("blocked", "leak scan blocked the build")

    failed = FakeGh(
        view={"status": "completed", "conclusion": "failure"},
        jobs=[
            {
                "name": "publish",
                "conclusion": "failure",
                "steps": [{"name": "Scan and commit", "conclusion": "failure"}],
            }
        ],
    )
    assert wait(pcfg, failed) == ("failed", "publish step failed")


def test_find_run_never_appears(pcfg):
    with pytest.raises(ActionsError, match="could not find the workflow run"):
        find(pcfg, FakeGh(runs=[]))


def test_find_run_ignores_runs_before_since(pcfg):
    old = [
        {"databaseId": 5, "displayTitle": f"publish {FOLDER}", "createdAt": "2026-12-01T09:00:00Z"}
    ]
    with pytest.raises(ActionsError, match="could not find the workflow run"):
        find(pcfg, FakeGh(runs=old))


def test_find_run_matches_only_this_folder(pcfg):
    other = {
        "databaseId": 5,
        "displayTitle": "publish 2026-12-01_other_task",
        "createdAt": "2026-12-01T10:00:30Z",
    }
    mine = {
        "databaseId": 6,
        "displayTitle": f"publish {FOLDER}",
        "createdAt": "2026-12-01T10:00:40Z",
    }
    gh = FakeGh(runs=[other, mine])
    assert find(pcfg, gh) == 6
    listed = gh.calls[0]
    assert listed[listed.index("--workflow") + 1] == "incoming.yml"
    with pytest.raises(ActionsError, match="could not find the workflow run"):
        find(pcfg, FakeGh(runs=[other]))


def test_wait_publish_times_out(pcfg):
    gh = FakeGh(view={"status": "in_progress", "conclusion": None})
    t = {"now": 0.0}

    def sleep(s):
        t["now"] += s

    got = publish.wait_publish(
        pcfg, FOLDER, 77, gh=gh, sleep=sleep, clock=lambda: t["now"], limit_s=100
    )
    assert got == ("failed", "publish timed out")


@pytest.mark.parametrize(
    ("conclusion", "jobs"),
    [
        ("cancelled", [{"name": "publish", "conclusion": "cancelled"}]),
        ("cancelled", []),  # cancelled before the job started
        ("failure", [{"name": "publish", "conclusion": "cancelled"}]),
    ],
)
def test_wait_publish_cancelled_run_is_failed(pcfg, conclusion, jobs):
    gh = FakeGh(view={"status": "completed", "conclusion": conclusion}, jobs=jobs)
    assert wait(pcfg, gh) == ("failed", "workflow cancelled")


def test_wait_publish_bad_branch_name_is_failed(pcfg):
    gh = FakeGh(
        view={"status": "completed", "conclusion": "failure"},
        jobs=[
            {
                "name": "publish",
                "conclusion": "failure",
                "steps": [
                    {"name": "Validate branch name", "conclusion": "failure"},
                    {"name": "Download artifact", "conclusion": "skipped"},
                    {"name": "Scan and commit", "conclusion": "skipped"},
                    {"name": actions.SCAN_BLOCK_STEP, "conclusion": "skipped"},
                ],
            }
        ],
    )
    assert wait(pcfg, gh) == ("failed", "publish step failed")


def test_wait_publish_skipped_job_is_failed(pcfg):
    gh = FakeGh(jobs=[{"name": "publish", "conclusion": "skipped"}])
    assert wait(pcfg, gh) == ("failed", "unexpected build result")


# ---------- dispatch, delete_incoming ----------


def ok_gh(calls, rc=0):
    def gh(args, *, input=None, timeout=60):
        calls.append(list(args))
        return subprocess.CompletedProcess([], rc, stdout="", stderr="no")

    return gh


def test_dispatch_starts_incoming_on_main_with_folder_and_sha(pcfg):
    calls = []
    publish.dispatch(pcfg, FOLDER, SHA, gh=ok_gh(calls))
    assert calls == [
        [
            "workflow",
            "run",
            "incoming.yml",
            "-R",
            "owner/daily",
            "--ref",
            "main",
            "-f",
            f"folder={FOLDER}",
            "-f",
            f"sha={SHA}",
        ]
    ]


@pytest.mark.parametrize("rc", [1, None])
def test_dispatch_failure_is_a_fixed_phrase(pcfg, rc):
    def gh(args, *, input=None, timeout=60):
        if rc is None:
            raise OSError("C:/Users/secret/gh.exe missing")
        return subprocess.CompletedProcess([], rc, stdout="", stderr="C:/Users/secret sk-ant-x")

    with pytest.raises(ActionsError, match="^could not start the publish workflow$"):
        publish.dispatch(pcfg, FOLDER, SHA, gh=gh)


@pytest.mark.parametrize(
    ("folder", "sha"),
    [
        (FOLDER, "abc"),
        (FOLDER, SHA.upper()),
        (FOLDER, "g" * 40),
        ("../2026-12-01_a_b", SHA),
        ("x", SHA),
    ],
)
def test_dispatch_validates_folder_and_sha_before_gh(pcfg, folder, sha):
    calls = []
    with pytest.raises(ActionsError, match="could not start the publish workflow"):
        publish.dispatch(pcfg, folder, sha, gh=ok_gh(calls))
    assert calls == []


def test_delete_incoming_deletes_only_the_branch_and_never_forces(pcfg):
    git = FakeGit()
    assert publish.delete_incoming(pcfg, FOLDER, git=git) is True
    pushes = [a[a.index("push") :] for a, _ in git.calls if "push" in a]
    assert pushes == [["push", "--quiet", "origin", "--delete", f"refs/heads/incoming/{FOLDER}"]]
    assert not any("--force" in a or "-f" in a for a, _ in git.calls)


def test_delete_incoming_failure_returns_false_without_detail(pcfg):
    git = FakeGit(fail_on="push", err=b"fatal: C:/Users/secret sk-ant-oat01-zzz")
    assert publish.delete_incoming(pcfg, FOLDER, git=git) is False


def test_delete_incoming_refuses_non_folder_names(pcfg):
    git = FakeGit()
    assert publish.delete_incoming(pcfg, "../main", git=git) is False
    assert git.calls == []
