import datetime as dt
import json
from dataclasses import replace

import pytest

from radar import articles, selector
from radar.articles import ArticleError, Writer
from radar.classify import Classifier
from radar.digest import CODEX_SCHEMA, run_digest
from radar.scanner import scan_file
from tests.conftest import FIXTURES, FakeModel

EMPTY = {"headline": "H", "overview": "O", "items": [], "rejected": [], "podcast_focus": ""}


def fenced(obj):
    return "ok\n```json\n" + json.dumps(obj) + "\n```\n"


def test_default_selector_is_codex():
    from radar.config import DigestCfg

    assert DigestCfg().selector == "codex"
    assert articles.selector_names(articles.Path("nowhere")) == ("codex",)


def test_check_schema_flags_missing_extra_and_wrong_types():
    errs = "\n".join(
        selector.check_schema(
            {**EMPTY, "headline": 3, "extra": 1, "items": [{"title": "x"}]}, CODEX_SCHEMA
        )
    )
    for part in (
        "headline must be a string",
        "unexpected key extra",
        "items[0] is missing post_ids",
    ):
        assert part in errs
    assert selector.check_schema(EMPTY, CODEX_SCHEMA) == []


def test_run_selector_retries_with_problems_then_writes(tmp_path, cfg, monkeypatch):
    prompts = []
    replies = iter([fenced({"headline": 1}), fenced(EMPTY)])

    def ask(c, prompt, timeout_s):
        prompts.append((prompt, timeout_s))
        return next(replies)

    monkeypatch.setattr(
        articles, "load_writer", lambda c, name=None: Writer("fake", "Fake", True, ask)
    )
    cfg.digest = replace(cfg.digest, selector="fake", selector_timeout_min=7)
    out = tmp_path / "result.json"
    selector.run_selector(cfg, "TASK TEXT", CODEX_SCHEMA, out, log=lambda s: None)
    assert json.loads(out.read_text(encoding="utf-8")) == EMPTY
    assert "TASK TEXT" in prompts[0][0] and "JSON schema" in prompts[0][0] and prompts[0][1] == 420
    assert "headline must be a string" in prompts[1][0]


def test_run_selector_gives_up_after_three_rounds(tmp_path, cfg, monkeypatch):
    monkeypatch.setattr(
        articles,
        "load_writer",
        lambda c, name=None: Writer("fake", "Fake", True, lambda *a: "no json"),
    )
    cfg.digest = replace(cfg.digest, selector="fake")
    with pytest.raises(ArticleError, match="after 3 rounds"):
        selector.run_selector(cfg, "T", CODEX_SCHEMA, tmp_path / "r.json", log=lambda s: None)
    assert not (tmp_path / "r.json").exists()


def test_run_digest_uses_the_selector_not_codex(cfg, store, monkeypatch):
    scan_file(
        FIXTURES / "feed_sample.json", store, Classifier(FakeModel(), "p"), log=lambda s: None
    )
    monkeypatch.setattr(
        articles,
        "load_writer",
        lambda c, name=None: Writer("fake", "Fake", True, lambda *a: fenced(EMPTY)),
    )
    cfg.digest = replace(cfg.digest, selector="fake")

    def codex_must_not_run(cmd, task):
        raise AssertionError("codex ran")

    res = run_digest(
        cfg, store, runner=codex_must_not_run, log=lambda s: None, today=dt.date(2026, 11, 19)
    )
    assert res is not None and res.kept == 0
    assert store.saved_posts(undigested_only=True) == []  # every candidate is marked digested
