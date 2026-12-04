import subprocess
from types import SimpleNamespace

import pytest

from radar.builds.local import llm
from radar.builds.local.docker import LocalError
from radar.builds.local.llm import DEMO, DEMO_SMALL
from radar.config import BuildsCfg, LlmCfg

HOST = "http://localhost:11434"


def make_cfg():
    return SimpleNamespace(llm=LlmCfg(host=HOST), builds=BuildsCfg())


class FakeHttp:
    def __init__(self, tags=None, loaded=()):
        self.tags = tags or []
        self.loaded = list(loaded)
        self.gets = []
        self.posts = []

    def get(self, url, timeout):
        self.gets.append(url)
        if url.endswith("/api/ps"):
            return {"models": [{"name": m} for m in self.loaded]}
        return {"models": [{"name": m} for m in self.tags]}

    def post(self, url, payload, timeout):
        self.posts.append((url, payload))


def test_prepare_gpu_unloads_and_returns_no_llm_env():
    http = FakeHttp(loaded=["a:1", "b:2"])
    env = llm.prepare(make_cfg(), "gpu", http=http)
    assert http.posts == [
        (f"{HOST}/api/generate", {"model": "a:1", "keep_alive": 0}),
        (f"{HOST}/api/generate", {"model": "b:2", "keep_alive": 0}),
    ]
    assert "OPENAI_BASE_URL" not in env


def test_prepare_llm_loads_demo():
    http = FakeHttp(loaded=["a:1"])
    env = llm.prepare(make_cfg(), "llm", http=http)
    assert http.posts[0] == (f"{HOST}/api/generate", {"model": "a:1", "keep_alive": 0})
    assert http.posts[-1] == (f"{HOST}/api/generate", {"model": "radar-demo", "keep_alive": "2h"})
    assert env == {
        "OPENAI_BASE_URL": "http://host.docker.internal:11434/v1",
        "OPENAI_API_KEY": "ollama",
        "RADAR_DEMO_MODEL": "radar-demo",
    }


def test_prepare_gpu_llm_uses_small():
    http = FakeHttp()
    env = llm.prepare(make_cfg(), "gpu+llm", http=http)
    assert env["RADAR_DEMO_MODEL"] == "radar-demo-small"
    assert http.posts[-1][1]["model"] == DEMO_SMALL


def test_prepare_cpu_unloads():
    http = FakeHttp(loaded=["a:1"])
    assert llm.prepare(make_cfg(), "cpu", http=http) == {}
    assert len(http.posts) == 1


def test_modelfile_bakes_context():
    runs = []
    seen = {}

    def run(argv, timeout):
        runs.append(list(argv))
        if argv[0] == "create":
            seen[argv[1]] = open(argv[argv.index("-f") + 1], encoding="utf-8").read()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    llm.ensure_demo_models(make_cfg(), run=run)
    assert seen[DEMO] == "FROM gpt-oss:20b\nPARAMETER num_ctx 32768"
    assert seen[DEMO_SMALL] == "FROM qwen3.5:9b\nPARAMETER num_ctx 16384"
    assert ["pull", "gpt-oss:20b"] in runs
    assert ["pull", "qwen3.5:9b"] in runs


def test_modelfile_deleted_after_create():
    paths = []

    def run(argv, timeout):
        if argv[0] == "create":
            paths.append(argv[argv.index("-f") + 1])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    llm.ensure_demo_models(make_cfg(), run=run)
    import os

    assert paths and not any(os.path.exists(p) for p in paths)


def test_pull_failure_raises_fixed_phrase():
    def run(argv, timeout):
        return subprocess.CompletedProcess(argv, 1, stdout="secret", stderr="boom")

    with pytest.raises(LocalError) as e:
        llm.ensure_demo_models(make_cfg(), run=run)
    assert "secret" not in str(e.value) and "boom" not in str(e.value)


def test_model_present_reads_tags():
    http = FakeHttp(tags=["radar-demo:latest"])
    assert llm.model_present(make_cfg(), "radar-demo", http=http) is True
    assert llm.model_present(make_cfg(), "radar-demo-small", http=http) is False


class Down:
    def get(self, url, timeout):
        raise OSError("refused")

    def post(self, url, payload, timeout):
        raise OSError("refused")


@pytest.mark.parametrize("hardware", ["llm", "gpu+llm"])
def test_ollama_down_raises_local_error_when_the_build_needs_the_llm(hardware):
    with pytest.raises(LocalError, match="Ollama is not running"):
        llm.prepare(make_cfg(), hardware, http=Down())


@pytest.mark.parametrize("hardware", ["cpu", "gpu"])
def test_ollama_down_is_fine_when_the_build_needs_no_llm(hardware):
    # nothing is loaded when Ollama is down, so the GPU is already free
    assert llm.prepare(make_cfg(), hardware, http=Down()) == {}


def test_ollama_down_still_raises_from_unload_all():
    with pytest.raises(LocalError, match="Ollama is not running"):
        llm.unload_all(make_cfg(), http=Down())


class Reply:
    """Answers every GET with one fixed reply, whatever its shape."""

    def __init__(self, reply):
        self.reply = reply
        self.posts = []

    def get(self, url, timeout):
        return self.reply

    def post(self, url, payload, timeout):
        self.posts.append(payload)


def test_odd_ps_reply_raises_not_running():
    with pytest.raises(LocalError, match="Ollama is not running"):
        llm.unload_all(make_cfg(), http=Reply({"models": [1]}))


def test_odd_tags_reply_raises_not_running():
    with pytest.raises(LocalError, match="Ollama is not running"):
        llm.model_present(make_cfg(), DEMO, http=Reply([]))


def test_unload_all_skips_entries_without_a_name():
    http = Reply({"models": [{"name": ""}, {"name": "a:1"}, {}]})
    llm.unload_all(make_cfg(), http=http)
    assert http.posts == [{"model": "a:1", "keep_alive": 0}]


def test_default_runner_argv_and_env(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["env"] = kw["env"]
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(llm.shutil, "which", lambda name: "C:/bin/ollama.exe")
    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    monkeypatch.setenv("RADAR_SECRET_TOKEN", "x")
    llm.ensure_demo_models(make_cfg())
    assert seen["argv"][:3] == ["C:/bin/ollama.exe", "create", "radar-demo-small"]
    assert "RADAR_SECRET_TOKEN" not in seen["env"]
    assert {k.upper() for k in seen["env"]} <= set(llm.ENV_ALLOW)
