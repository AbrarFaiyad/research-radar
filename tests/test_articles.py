import json
from dataclasses import replace

import pytest

from radar import articles, cli, settings
from radar.articles import ArticleError, Writer
from radar.config import DEFAULT_SECTIONS, ArticlesCfg, load_config
from radar.pipeline import StageSkipped

RESULT = {
    "items": [
        {
            "title": "LoRA for MACE",
            "kind": "paper",
            "primary_url": "https://arxiv.org/abs/2611.00001",
            "relevance": "SECRET-RELEVANCE core to the thesis",
            "post_ids": ["SECRET-POST-ID"],
            "finding": "A finding.",
        }
    ]
}

GOOD = {
    "title": "LoRA for MACE",
    "problem": "Fine-tuning large pretrained atomic models for a new chemical system is slow and costly because every weight must be updated.",
    "method": "The authors add low-rank adapters to a MACE model and train only those on molten LiCl-KCl data.",
    "results": "The adapted model matched full fine-tuning force errors with 3 percent of the trainable weights. Training time fell by half. The authors report this on one test set.",
    "novelty": "Low-rank adapters replace full fine-tuning as the way to specialise a pretrained atomic model.",
    "limits": "Only one molten salt system is tested, so transfer to other melts is not shown. The authors do not report training cost on larger models.",
    "basis": "full_text",
}


def make_cfg(tmp_path, writer="codex", markers=(), **art):
    cfg = load_config()
    cfg = replace(
        cfg,
        root=tmp_path,
        data_dir=tmp_path / "data",
        articles=replace(ArticlesCfg(), writer=writer, **art),
        profile=replace(cfg.profile, private_markers=list(markers)),
    )
    folder = cfg.digests_dir / "2026-12-11"
    folder.mkdir(parents=True)
    (folder / "codex_result.json").write_text(json.dumps(RESULT), encoding="utf-8")
    return cfg, folder


def fake_writer(replies, can_browse=True, seen=None):
    it = iter(replies)

    def ask(cfg, prompt, timeout_s):
        if seen is not None:
            seen.append(prompt)
        return next(it)

    return Writer("fake", "Fake", can_browse, ask)


def fenced(obj):
    return "Here you go\n```json\n" + json.dumps(obj) + "\n```\n"


def test_default_writer_is_off_and_default_layout_parses():
    assert ArticlesCfg().writer == "none"
    secs = articles.parse_sections(DEFAULT_SECTIONS)
    assert [s.key for s in secs] == ["problem", "method", "results", "novelty", "limits"]


def test_parse_sections_rejects_bad_lines():
    for bad in (
        "problem | Problem | 6-30 | 1",
        "title | Title | 6-30 | 1 | x",
        "a | A | 30-6 | 1 | x",
        "a | A | x | 1 | x",
        "Bad Key | A | 1-5 | 1 | x",
    ):
        with pytest.raises(ArticleError):
            articles.parse_sections([bad])
    with pytest.raises(ArticleError, match="repeated"):
        articles.parse_sections(["a | A | 1-5 | 1 | x", "a | B | 1-5 | 1 | x"])
    with pytest.raises(ArticleError, match="no sections"):
        articles.parse_sections([])


def test_writes_saved_file_and_sends_only_public_fields(tmp_path):
    cfg, folder = make_cfg(tmp_path)
    seen = []
    rec = articles.write_articles(cfg, folder, fake_writer([fenced([GOOD])], seen=seen))
    assert rec == {"folder": "2026-12-11", "articles": 1, "rounds": 1, "writer": "fake"}
    saved = json.loads((folder / "articles.json").read_text(encoding="utf-8"))
    assert saved[0]["title"] == "LoRA for MACE" and saved[0]["basis"] == "full_text"
    assert [s["key"] for s in saved[0]["sections"]] == [
        "problem",
        "method",
        "results",
        "novelty",
        "limits",
    ]
    assert saved[0]["sections"][3]["label"] == "What is new"
    assert "SECRET" not in seen[0] and "A finding." in seen[0]
    assert "Total across the sections: at most 200 words" in seen[0]


def test_custom_layout_drives_prompt_check_and_file(tmp_path):
    cfg, folder = make_cfg(
        tmp_path,
        sections=["gist | The gist | 3-12 | 1 | One plain sentence on the work"],
        max_words=30,
        style="Plain words only.",
    )
    seen = []
    ok = {
        "title": "LoRA for MACE",
        "gist": "Small adapters make big atomic models cheap to tune.",
        "basis": "abstract",
    }
    articles.write_articles(cfg, folder, fake_writer([fenced([ok])], seen=seen))
    assert "gist (The gist): One plain sentence on the work. 3 to 12 words" in seen[0]
    assert "Style: Plain words only." in seen[0]
    saved = json.loads((folder / "articles.json").read_text(encoding="utf-8"))
    assert saved[0]["sections"] == [{"key": "gist", "label": "The gist", "text": ok["gist"]}]


def test_failed_check_feeds_problems_back_then_succeeds(tmp_path):
    cfg, folder = make_cfg(tmp_path)
    bad = {**GOOD, "problem": "Short."}
    seen = []
    rec = articles.write_articles(
        cfg, folder, fake_writer([fenced([bad]), fenced([GOOD])], seen=seen)
    )
    assert rec["rounds"] == 2
    assert "problem is 1 words" in seen[1]


def test_three_failed_rounds_raise_and_write_nothing(tmp_path):
    cfg, folder = make_cfg(tmp_path)
    bad = {**GOOD, "problem": "Short."}
    with pytest.raises(ArticleError, match="after 3 rounds"):
        articles.write_articles(cfg, folder, fake_writer([fenced([bad])] * 3))
    assert not (folder / "articles.json").exists()


def test_writer_that_cannot_browse_is_forced_to_stored_text(tmp_path):
    cfg, folder = make_cfg(tmp_path)
    seen = []
    articles.write_articles(cfg, folder, fake_writer([fenced([GOOD])], can_browse=False, seen=seen))
    assert (
        json.loads((folder / "articles.json").read_text(encoding="utf-8"))[0]["basis"]
        == "stored_text"
    )
    assert "always stored_text" in seen[0]


def test_private_marker_blocks_the_prompt(tmp_path):
    cfg, folder = make_cfg(tmp_path, markers=["a finding"])
    called = []

    def ask(c, p, t):
        called.append(1)
        return ""

    with pytest.raises(ArticleError, match="private marker"):
        articles.write_articles(cfg, folder, Writer("f", "F", True, ask))
    assert not called


def test_writer_crash_becomes_article_error(tmp_path):
    cfg, folder = make_cfg(tmp_path)

    def boom(c, p, t):
        raise RuntimeError("no signal")

    with pytest.raises(ArticleError, match="writer f failed: no signal"):
        articles.write_articles(cfg, folder, Writer("f", "F", True, boom))


def test_checker_flags_title_basis_keys_and_length():
    secs = articles.parse_sections(DEFAULT_SECTIONS)
    items = [{"title": "LoRA for MACE"}]
    errs = "\n".join(
        articles.check_articles(
            items, [{**GOOD, "title": "x", "basis": "guess", "extra": 1}], secs, 200
        )
    )
    for part in ("keys must be exactly", "title does not match", "basis must be"):
        assert part in errs
    assert articles.check_articles(items, [GOOD], secs, 200) == []
    assert "total is" in "\n".join(articles.check_articles(items, [GOOD], secs, 50))
    linked = {**GOOD, "method": GOOD["method"] + " See https://x.org now."}
    assert "link, markdown" in "\n".join(articles.check_articles(items, [linked], secs, 200))


def test_local_writer_is_discovered_by_name_and_loaded_on_use(tmp_path):
    d = tmp_path / "config" / "local_writers"
    d.mkdir(parents=True)
    (d / "mine.py").write_text(
        "LABEL = 'Mine'\nCAN_BROWSE = False\n"
        "def ask(prompt, timeout_s):\n    return 'timeout=%s' % timeout_s\n",
        encoding="utf-8",
    )
    (d / "Bad-Name.py").write_text("x = 1\n", encoding="utf-8")
    assert articles.writer_names(tmp_path) == ("none", "codex", "ollama", "mine")
    cfg, _ = make_cfg(tmp_path, writer="mine", timeout_min=2)
    w = articles.load_writer(cfg)
    assert (w.name, w.label, w.can_browse) == ("mine", "Mine", False)
    assert w.ask(cfg, "p", 120) == "timeout=120"


def test_unknown_or_broken_local_writer_is_an_article_error(tmp_path):
    cfg, _ = make_cfg(tmp_path, writer="ghost")
    with pytest.raises(ArticleError, match="no article writer named"):
        articles.load_writer(cfg)
    d = tmp_path / "config" / "local_writers"
    d.mkdir(parents=True)
    (d / "broken.py").write_text("raise ValueError('x')\n", encoding="utf-8")
    (d / "noask.py").write_text("LABEL = 'x'\n", encoding="utf-8")
    for name, msg in (("broken", "failed to load"), ("noask", "no ask")):
        with pytest.raises(ArticleError, match=msg):
            articles.load_writer(replace(cfg, articles=replace(cfg.articles, writer=name)))


def test_the_shared_code_never_names_the_personal_writer():
    root = load_config().root
    for rel in ("src/radar", "config/config.example.toml", "README.md"):
        p = root / rel
        files = (
            [p]
            if p.is_file()
            else [f for f in p.rglob("*") if f.suffix in {".py", ".html", ".js", ".md", ".toml"}]
        )
        for f in files:
            assert "pigg" + "yback" not in f.read_text(encoding="utf-8").lower(), f
            assert "chatgpt" + "_web" not in f.read_text(encoding="utf-8").lower(), f


def test_settings_schema_offers_writers_and_checks_the_layout():
    by = {f.id: f for f in settings.SCHEMA}
    assert {"none", "codex", "ollama"} <= set(by["articles.writer"].choices)
    with pytest.raises(settings.SettingsError) as e:
        settings.validate({"articles.sections": ["only | three | parts"]}, {})
    assert "articles.sections" in e.value.errors
    assert settings.validate({"articles.sections": DEFAULT_SECTIONS}, {}) == {
        "articles.sections": DEFAULT_SECTIONS
    }


def test_stage_is_skipped_when_off_and_when_no_digest(tmp_path):
    cfg, _ = make_cfg(tmp_path, writer="none")
    with pytest.raises(StageSkipped, match="off"):
        cli.stage_articles(cfg)
    cfg, folder = make_cfg(tmp_path / "x")
    (folder / "codex_result.json").unlink()
    with pytest.raises(StageSkipped, match="no new digest"):
        cli.stage_articles(cfg, folder.name)


def test_parse_reply_accepts_inline_code_and_surrounding_text():
    from radar.articles import ArticleError, parse_reply

    assert parse_reply('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_reply('`{\n  "a": 1\n}`') == {"a": 1}
    assert parse_reply('Here it is:\n{"a": [1, 2]}\nDone.') == {"a": [1, 2]}
    assert parse_reply("[1, 2]") == [1, 2]
    import pytest

    with pytest.raises(ArticleError):
        parse_reply("no json here")
