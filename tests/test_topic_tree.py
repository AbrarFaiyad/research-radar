import json
import os
import time

import pytest

from radar import knowledge, topic_tree
from radar.pipeline import LockHeld

MATCALC = "https://github.com/example/matcalc"
WID = "w:gh:example/matcalc"


def _item(title="MatCalc", url=MATCALC, **kw):
    base = {
        "title": title,
        "primary_url": url,
        "code_url": url,
        "what": "A calculator.",
        "novelty": "new",
    }
    return {**base, **kw}


def _digest(cfg, name, items):
    d = cfg.digests_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "codex_result.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    return d


def _save_map(cfg, g):
    g.save(cfg.data_dir / "knowledge_graph.json")


def test_work_rows_reads_what_by_url_and_blanks_missing(cfg):
    _digest(cfg, "2026-12-01", [_item(title="Other title", what="Calculator for MLIPs.")])
    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    g.nodes[WID]["folders"].append("2026-12-09")  # folder that does not exist
    rows = topic_tree.work_rows(cfg, g)
    assert rows == [
        {"work_id": WID, "title": "MatCalc", "url": MATCALC, "what": "Calculator for MLIPs."}
    ]

    lonely = knowledge.Graph()
    knowledge.merge_day(lonely, "2026-12-09", "2026-12-09", [_item()])
    lonely.nodes[WID]["folders"] = ["no-such-folder"]
    assert topic_tree.work_rows(cfg, lonely)[0]["what"] == ""


def test_classify_places_works_and_drops_old_topics(cfg):
    _digest(cfg, "2026-12-01", [_item()])
    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    knowledge.ensure_path(g, ["Old area"])
    _save_map(cfg, g)

    argv = []

    def fake_runner(cmd, task):
        argv.append(cmd)
        out = cmd[cmd.index("-o") + 1]
        assignments = [
            {"work_id": WID, "topic_path": ["ML potentials", "Foundation models"]},
            {"work_id": "w:nope", "topic_path": ["X"]},
        ]
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"assignments": assignments}, f)

    assert topic_tree.classify(cfg, runner=fake_runner) == (1, 1)
    assert "--search" not in argv[0] and "--output-schema" in argv[0]

    g = knowledge.Graph.load(cfg.data_dir / "knowledge_graph.json")
    assert g.nodes[WID]["topic"] == "t:ml-potentials/foundation-models"
    assert "t:old-area" not in g.nodes
    assert "w:nope" not in g.nodes
    assert {(e["src"], e["dst"]) for e in g.edges if e["kind"] == "subtopic_of"} == {
        ("t:ml-potentials/foundation-models", "t:ml-potentials")
    }
    assert any(
        e["kind"] == "about" and e["src"] == WID and e["dst"] == g.nodes[WID]["topic"]
        for e in g.edges
    )


def _write_result(cmd, assignments):
    out = cmd[cmd.index("-o") + 1]
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"assignments": assignments}, f)


def test_place_missing_without_unplaced_works_skips_codex(cfg):
    def boom(cmd, task):
        raise AssertionError("codex must not run")

    assert topic_tree.place_missing(cfg, knowledge.Graph(), runner=boom) == 0


def test_place_missing_reuses_leaf_and_puts_rest_under_other(cfg):
    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    knowledge.merge_day(
        g, "2026-12-01", "2026-12-01", [_item("Other paper", "https://arxiv.org/abs/2611.00002")]
    )
    knowledge.ensure_path(g, ["ML potentials"])

    def fake_runner(cmd, task):
        _write_result(cmd, [{"work_id": WID, "topic_path": ["ML potentials"]}])

    assert topic_tree.place_missing(cfg, g, runner=fake_runner) == 2
    assert g.nodes[WID]["topic"] == "t:ml-potentials"
    assert g.nodes["w:arxiv:2611.00002"]["topic"] == "t:other"
    assert g.nodes["t:other"]["depth"] == 1
    assert [n for n, v in g.nodes.items() if v.get("kind") == "topic" and v.get("depth") == 1] == [
        "t:ml-potentials",
        "t:other",
    ]


def test_classify_places_works_codex_left_out(cfg):
    _digest(cfg, "2026-12-01", [_item()])
    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    knowledge.merge_day(
        g, "2026-12-01", "2026-12-01", [_item("Other paper", "https://arxiv.org/abs/2611.00002")]
    )
    _save_map(cfg, g)

    calls = []

    def fake_runner(cmd, task):
        calls.append(cmd)
        if len(calls) == 1:
            _write_result(
                cmd, [{"work_id": WID, "topic_path": ["ML potentials", "Foundation models"]}]
            )
        else:
            _write_result(cmd, [{"work_id": "w:arxiv:2611.00002", "topic_path": ["ML potentials"]}])

    assert topic_tree.classify(cfg, runner=fake_runner) == (1, 2)
    assert len(calls) == 2

    g = knowledge.Graph.load(cfg.data_dir / "knowledge_graph.json")
    assert g.nodes[WID]["topic"] == "t:ml-potentials/foundation-models"
    assert g.nodes["w:arxiv:2611.00002"]["topic"] == "t:ml-potentials"


def test_graph_place_missing_cli(cfg, monkeypatch, capsys):
    from radar import cli

    g = knowledge.Graph()
    knowledge.merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    _save_map(cfg, g)

    def fake_runner(cmd, task):
        _write_result(cmd, [{"work_id": WID, "topic_path": ["Hardware"]}])

    monkeypatch.setattr(topic_tree, "run_codex", fake_runner)
    assert cli.cmd_graph(cfg, cli.build_parser().parse_args(["graph", "--place-missing"])) == 0
    assert "placed 1 works" in capsys.readouterr().out
    g = knowledge.Graph.load(cfg.data_dir / "knowledge_graph.json")
    assert g.nodes[WID]["topic"] == "t:hardware"


def test_classify_without_works_skips_codex(cfg):
    _save_map(cfg, knowledge.Graph())

    def boom(cmd, task):
        raise AssertionError("codex must not run")

    assert topic_tree.classify(cfg, runner=boom) == (0, 0)


def test_carry_topics_keeps_tree_for_shared_works_only():
    old = knowledge.Graph()
    knowledge.merge_day(
        old,
        "2026-12-01",
        "2026-12-01",
        [
            _item("A", "https://arxiv.org/abs/2611.00001", topic_path=["MLIP", "Foundation"]),
            _item("B", "https://arxiv.org/abs/2611.00002", topic_path=["MLIP"]),
        ],
    )
    new = knowledge.Graph()
    knowledge.merge_day(
        new,
        "2026-12-02",
        "2026-12-02",
        [
            _item("A", "https://arxiv.org/abs/2611.00001"),
            _item("C", "https://arxiv.org/abs/2611.00003"),
        ],
    )
    knowledge.carry_topics(old, new)

    assert "t:mlip" in new.nodes and "t:mlip/foundation" in new.nodes
    a = "w:arxiv:2611.00001"
    assert new.nodes[a]["topic"] == "t:mlip/foundation"
    assert any(
        e["kind"] == "about" and e["src"] == a and e["dst"] == "t:mlip/foundation"
        for e in new.edges
    )
    assert {(e["src"], e["dst"]) for e in new.edges if e["kind"] == "subtopic_of"} == {
        ("t:mlip/foundation", "t:mlip")
    }
    assert "w:arxiv:2611.00002" not in new.nodes
    assert "topic" not in new.nodes["w:arxiv:2611.00003"]


def test_graph_rebuild_keeps_topics_from_saved_map(cfg, capsys):
    from radar import cli

    _digest(cfg, "2026-12-01", [_item(topic_path=[])])
    old = knowledge.Graph()
    knowledge.merge_day(old, "2026-12-01", "2026-12-01", [_item(topic_path=["ML potentials"])])
    _save_map(cfg, old)
    assert cli.cmd_graph(cfg, cli.build_parser().parse_args(["graph", "--rebuild"])) == 0
    g = knowledge.Graph.load(cfg.data_dir / "knowledge_graph.json")
    assert g.nodes[WID]["topic"] == "t:ml-potentials"


def test_graph_classify_takes_run_lock(cfg):
    from radar import cli

    _save_map(cfg, knowledge.Graph())
    # Hold the lock as another live process (the parent of this test run); the lock is
    # re-entrant for the current pid, so it cannot be taken here.
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "run.lock").write_text(
        json.dumps({"pid": os.getppid(), "owner": "digest", "since": time.time()}),
        encoding="utf-8",
    )
    with pytest.raises(LockHeld):
        cli.cmd_graph(cfg, cli.build_parser().parse_args(["graph", "--classify"]))
