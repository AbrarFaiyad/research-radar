import datetime as dt
import json

from radar import knowledge
from radar.digest import (
    CODEX_SCHEMA,
    apply_novelty,
    build_codex_task,
    render_markdown,
    run_digest,
)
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
        topic_path=["MLIP"],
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
    assert (
        "## Covered before" not in seen["task"] and "- Links match covered work" not in seen["task"]
    )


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
        title="MatCalc 2",
        primary_url="https://x.org/mc2",
        code_url="",
        novelty="update",
        prior_title="MatCalc",
        whats_new="Adds phonon benchmarks.",
    )
    res = run_digest(cfg, store, runner=_runner_for(_result(upd)), log=lambda s: None, today=TODAY)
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
    upd = _item(
        title="Other",
        primary_url="https://x.org/o",
        code_url="",
        novelty="update",
        prior_title="Never covered",
    )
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


def test_graph_none_normalizes_novelty_to_new():
    upd = _item(novelty="update", prior_title="MatCalc", whats_new="More.")
    rep = _item(title="R", primary_url="https://x.org/r", code_url="", novelty="repeat")
    out = apply_novelty(_result(upd, rep), None)
    assert [i["novelty"] for i in out["items"]] == ["new", "new"] and out["repeats"] == []
    assert "Update on" not in render_markdown(out, "d", 2)


def test_repeat_without_matching_work_is_kept_as_new():
    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "f", [_item()])
    stray = _item(
        title="Stray",
        primary_url="https://x.org/s",
        code_url="",
        novelty="repeat",
        prior_title="Never covered",
    )
    out = apply_novelty(_result(stray), g)
    assert out["repeats"] == [] and out["items"][0]["novelty"] == "new"
    by_prior = _item(
        title="Renamed",
        primary_url="https://x.org/n",
        code_url="",
        novelty="repeat",
        prior_title="MatCalc",
    )
    out = apply_novelty(_result(by_prior), g)
    assert [i["title"] for i in out["repeats"]] == ["Renamed"] and out["items"] == []


def _map(cfg):
    return knowledge.Graph.load(cfg.data_dir / "knowledge_graph.json")


def test_digest_writes_delta_and_map(cfg, store):
    _post(store)
    res = run_digest(
        cfg, store, runner=_runner_for(_result(_item())), log=lambda s: None, today=TODAY
    )
    delta = json.loads((res.folder / "graph_delta.json").read_text(encoding="utf-8"))
    assert delta["day"] == "2026-12-03" and delta["folder"] == res.folder.name
    assert any(n["id"].startswith("w:") for n in delta["nodes"])
    assert any(n.startswith("w:") for n in _map(cfg).nodes)


def test_second_day_update_adds_updates_edge(cfg, store):
    _graph_file(cfg)
    _post(store)
    upd = _item(
        title="MatCalc 2",
        primary_url="https://x.org/mc2",
        code_url="",
        novelty="update",
        prior_title="MatCalc",
        whats_new="Adds phonons.",
    )
    run_digest(cfg, store, runner=_runner_for(_result(upd)), log=lambda s: None, today=TODAY)
    assert [e["kind"] for e in _map(cfg).edges].count("updates") == 1


def test_repeats_are_not_merged(cfg, store):
    _graph_file(cfg)
    before = (cfg.data_dir / "knowledge_graph.json").read_text(encoding="utf-8")
    _post(store)
    run_digest(
        cfg,
        store,
        runner=_runner_for(_result(_item(novelty="repeat", prior_title="MatCalc"))),
        log=lambda s: None,
        today=TODAY,
    )
    assert (cfg.data_dir / "knowledge_graph.json").read_text(encoding="utf-8") == before


def test_disabled_knowledge_writes_no_delta_or_map(cfg, store):
    cfg.knowledge.enabled = False
    _post(store)
    res = run_digest(
        cfg, store, runner=_runner_for(_result(_item())), log=lambda s: None, today=TODAY
    )
    assert not (res.folder / "graph_delta.json").exists()
    assert not (cfg.data_dir / "knowledge_graph.json").exists()


def test_corrupt_map_not_overwritten_and_digest_stands(cfg, store):
    path = cfg.data_dir / "knowledge_graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{not json")
    _post(store)
    res = run_digest(
        cfg, store, runner=_runner_for(_result(_item())), log=lambda s: None, today=TODAY
    )
    assert res.kept == 1 and not (res.folder / "graph_delta.json").exists()
    assert path.read_bytes() == b"{not json"


def test_merge_failure_leaves_digest_intact(cfg, store, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("merge exploded")

    monkeypatch.setattr(knowledge, "merge_day", boom)
    _post(store)
    logs, audio = [], []
    res = run_digest(
        cfg,
        store,
        runner=_runner_for(_result(_item())),
        log=logs.append,
        today=TODAY,
        make_audio=lambda f, r: audio.append(1),
    )
    assert res.kept == 1 and res.summary_md.exists() and audio == [1]
    assert any("knowledge map merge failed" in line for line in logs)


def test_graph_rebuild_command(cfg, capsys):
    from radar import cli

    for name in ("2026-12-01", "2026-12-02"):
        d = cfg.digests_dir / name
        d.mkdir(parents=True)
        (d / "codex_result.json").write_text(json.dumps(_result(_item())), encoding="utf-8")
    assert cli.cmd_graph(cfg, cli.build_parser().parse_args(["graph", "--rebuild"])) == 0
    out = capsys.readouterr().out
    g = _map(cfg)
    assert f"{len(g.nodes)} nodes" in out and f"{len(g.edges)} edges" in out
    assert [n for n in g.nodes if n.startswith("w:")] == ["w:gh:example/matcalc"]


def test_schema_requires_topic_path_and_drops_topics():
    item = CODEX_SCHEMA["properties"]["items"]["items"]
    assert "topic_path" in item["required"] and "topics" not in item["required"]
    assert "topics" not in item["properties"]
    assert item["properties"]["topic_path"] == {
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "maxItems": 3,
    }


def test_task_outlines_existing_tree(cfg, store):
    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "f", [_item(topic_path=["MLIP", "Foundation"])])
    _post(store)
    task = build_codex_task(store.saved_posts(), "p", _template(cfg), 5, 15, graph=g)
    assert "## Topic tree" in task
    assert "- MLIP (1 works)\n  - Foundation (1 works)" in task


def test_task_says_tree_empty_and_omits_section_without_map(cfg, store):
    _post(store)
    rows = store.saved_posts()
    empty = build_codex_task(rows, "p", _template(cfg), 5, 15, graph=knowledge.Graph())
    assert "## Topic tree\n\nThe tree is empty. Start it with core topics" in empty
    assert "## Topic tree" not in build_codex_task(rows, "p", _template(cfg), 5, 15)


def test_disabled_knowledge_sends_no_topic_tree(cfg, store):
    _graph_file(cfg)
    cfg.knowledge.enabled = False
    _post(store)
    seen = {}
    run_digest(
        cfg, store, runner=_runner_for(_result(_item()), seen), log=lambda s: None, today=TODAY
    )
    assert "## Topic tree" not in seen["task"]


def test_codex_topic_path_places_work_in_map_tree(cfg, store):
    _graph_file(cfg)
    _post(store)
    item = _item(
        title="Fresh",
        primary_url="https://x.org/fresh",
        code_url="",
        sources=[],
        topic_path=["ML potentials", "Foundation models"],
    )
    res = run_digest(cfg, store, runner=_runner_for(_result(item)), log=lambda s: None, today=TODAY)
    g = _map(cfg)
    work = next(n for i, n in g.nodes.items() if i.startswith("w:") and n.get("title") == "Fresh")
    assert work["topic"] == "t:ml-potentials/foundation-models"
    delta = json.loads((res.folder / "graph_delta.json").read_text(encoding="utf-8"))
    ids = {n["id"] for n in delta["nodes"]}
    assert {"t:ml-potentials", "t:ml-potentials/foundation-models"} <= ids


def test_prompt_template_asks_for_topic_path_and_formats(cfg, store):
    template = _template(cfg)
    assert "topic_path:" in template and "topics:" not in template
    _post(store)
    task = build_codex_task(store.saved_posts(), "p", template, 5, 15, graph=knowledge.Graph())
    assert "{tree}" not in task and "{covered}" not in task
