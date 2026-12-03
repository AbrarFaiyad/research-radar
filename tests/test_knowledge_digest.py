import datetime as dt
import json

from radar import knowledge
from radar.digest import apply_novelty, build_codex_task, render_markdown, run_digest
from radar.models import RawPost, Verdict
from tests.test_digest_podcast import FAKE_RESULT

TODAY = dt.date(2026, 12, 3)
MATCALC = "https://github.com/example/matcalc"


def _item(**kw):
    base = dict(
        FAKE_RESULT["items"][0],
        title="MatCalc",
        primary_url=MATCALC,
        code_url=MATCALC,
        sources=[],
        novelty="new",
        prior_title="",
        whats_new="",
        topics=["mlip"],
    )
    return {**base, **kw}


def _graph_file(cfg):
    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    g.save(cfg.data_dir / "knowledge_graph.json")
    return g


def _post(store, key="m", links=(MATCALC,)):
    return store.add_post(
        RawPost.from_dict({"key": key, "author": "A", "text": "matcalc news " * 10}),
        Verdict("core", "paper", [], "s", "r"),
        [{"url": u} for u in links],
    )


def _template(cfg):
    return (cfg.root / "prompts" / "codex_digest.md").read_text(encoding="utf-8")


def _runner_for(result, seen=None):
    def runner(cmd, task):
        if seen is not None:
            seen["task"] = task
        with open(cmd[cmd.index("-o") + 1], "w", encoding="utf-8") as f:
            json.dump(result, f)

    return runner


def _result(*items):
    return dict(FAKE_RESULT, items=list(items))


def test_candidate_block_and_covered_section(cfg, store):
    g = _graph_file(cfg)
    _post(store)
    task = build_codex_task(
        store.saved_posts(), "p", _template(cfg), 5, 15, graph=g, covered_limit=300
    )
    assert "- Links match covered work MatCalc (first covered 2026-12-01)" in task
    assert "## Covered before" in task and "- MatCalc (first covered 2026-12-01)" in task


def test_covered_section_capped_and_absent_when_empty(cfg, store):
    g = knowledge.Graph()
    items = [_item(title=f"W{i}", primary_url=f"https://x.org/{i}", code_url="") for i in range(5)]
    knowledge.merge_day(g, "2026-12-01", "f", items)
    _post(store, links=())
    rows = store.saved_posts()
    task = build_codex_task(rows, "p", _template(cfg), 5, 15, graph=g, covered_limit=2)
    assert task.count("(first covered") == 2
    assert "## Covered before" not in build_codex_task(
        rows, "p", _template(cfg), 5, 15, graph=knowledge.Graph()
    )
    assert "## Covered before" not in build_codex_task(rows, "p", _template(cfg), 5, 15)


def test_disabled_knowledge_sends_no_covered_section(cfg, store):
    _graph_file(cfg)
    cfg.knowledge.enabled = False
    _post(store)
    seen = {}
    run_digest(
        cfg, store, runner=_runner_for(_result(_item()), seen), log=lambda s: None, today=TODAY
    )
    assert "## Covered before" not in seen["task"] and "- Links match covered work" not in seen["task"]


def test_repeats_dropped_from_outputs_but_kept_in_json(cfg, store):
    _graph_file(cfg)
    _post(store)
    fresh = _item(title="Fresh", primary_url="https://x.org/fresh", code_url="", sources=[])
    rep = _item(novelty="repeat", prior_title="MatCalc")
    res = run_digest(
        cfg, store, runner=_runner_for(_result(fresh, rep)), log=lambda s: None, today=TODAY
    )
    assert res.kept == 1
    md = res.summary_md.read_text(encoding="utf-8")
    assert "Fresh" in md and "MatCalc" not in md
    assert MATCALC not in (res.folder / "sources.txt").read_text(encoding="utf-8")
    saved = json.loads((res.folder / "codex_result.json").read_text(encoding="utf-8"))
    assert [i["title"] for i in saved["items"]] == ["Fresh"]
    assert [i["title"] for i in saved["repeats"]] == ["MatCalc"]


def test_update_renders_label_and_whats_new(cfg, store):
    _graph_file(cfg)
    _post(store)
    upd = _item(
        title="MatCalc 2", primary_url="https://x.org/mc2", code_url="", novelty="update",
        prior_title="MatCalc", whats_new="Adds phonon benchmarks.",
    )
    res = run_digest(
        cfg, store, runner=_runner_for(_result(upd)), log=lambda s: None, today=TODAY
    )
    md = res.summary_md.read_text(encoding="utf-8")
    assert "**Update on MatCalc** (first covered 2026-12-01)" in md
    assert "What's new: Adds phonon benchmarks." in md


def test_all_repeats_says_nothing_new_and_skips_hooks(cfg, store):
    _graph_file(cfg)
    _post(store)
    calls = []
    res = run_digest(
        cfg,
        store,
        runner=_runner_for(_result(_item(novelty="repeat", prior_title="MatCalc"))),
        make_audio=lambda f, r: calls.append("audio"),
        after_codex=lambda f, r: calls.append("builds"),
        log=lambda s: None,
        today=TODAY,
    )
    assert "Nothing new today" in res.summary_md.read_text(encoding="utf-8")
    assert calls == [] and res.kept == 0
    assert store.saved_posts(undigested_only=True) == []


def test_update_with_unknown_prior_becomes_new():
    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "f", [_item()])
    upd = _item(title="Other", primary_url="https://x.org/o", code_url="", novelty="update",
                prior_title="Never covered")
    out = apply_novelty(_result(upd), g)
    assert out["items"][0]["novelty"] == "new" and out["repeats"] == []
    assert "Update on" not in render_markdown(out, "d", 1)


def test_corrupt_map_runs_digest_unfiltered_and_untouched(cfg, store):
    path = cfg.data_dir / "knowledge_graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{not json")
    _post(store)
    logs, seen = [], {}
    rep = _item(novelty="repeat", prior_title="MatCalc")
    res = run_digest(
        cfg, store, runner=_runner_for(_result(rep), seen), log=logs.append, today=TODAY
    )
    assert res is not None and res.kept == 1
    assert "## Covered before" not in seen["task"]
    assert any("without the repeat filter" in line for line in logs)
    assert path.read_bytes() == b"{not json"
