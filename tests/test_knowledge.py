import json

import pytest

from radar.knowledge import (
    Graph,
    GraphCorrupt,
    clear_topics,
    covered_lines,
    ensure_path,
    find_work,
    match_keys,
    merge_day,
    rebuild,
    topic_slug,
    tree_lines,
)


def test_keys_arxiv_strips_version():
    keys = match_keys(["https://arxiv.org/abs/2611.41399v2"], "")
    assert "arxiv:2611.41399" in keys
    keys = match_keys(["https://arxiv.org/pdf/2611.41399v3.pdf"], "")
    assert "arxiv:2611.41399" in keys


def test_keys_doi_lowercased():
    keys = match_keys(["https://doi.org/10.1038/S41586-024-0001-X"], "")
    assert "doi:10.1038/s41586-024-0001-x" in keys


def test_keys_github_tree_and_git():
    keys = match_keys(["https://github.com/Owner/Repo/tree/main/x"], "")
    assert "gh:owner/repo" in keys
    keys = match_keys(["https://github.com/Owner/Repo.git"], "")
    assert "gh:owner/repo" in keys


def test_keys_pypi_and_url_and_title():
    keys = match_keys(
        ["https://pypi.org/project/matcalc/", "https://Example.com/a/b/?q=1#frag"],
        "MatCalc:  A Workflow -- Harness!",
    )
    assert "pypi:matcalc" in keys
    assert "url:example.com/a/b" in keys
    assert "title:matcalc a workflow harness" in keys


def test_title_truncated_80():
    keys = match_keys([], "a" * 200)
    assert "title:" + "a" * 80 in keys


def _item(title="Work A", url="https://arxiv.org/abs/2611.00001", **kw):
    d = {"title": title, "kind": "preprint", "primary_url": url, "sources": []}
    d.update(kw)
    return d


def test_find_work_hit_and_miss():
    g = Graph()
    merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    assert find_work(g, {"arxiv:2611.00001"}) == "w:arxiv:2611.00001"
    assert find_work(g, {"arxiv:9999.99999"}) is None


def test_topic_slug():
    assert topic_slug("ML Potentials & Benchmarks") == "ml-potentials-benchmarks"


def test_ensure_path_creates_chain_and_reuses():
    g = Graph()
    touched = []
    leaf, pairs = ensure_path(
        g,
        ["ML potentials", "Foundation models"],
        touch=lambda nid, node: (touched.append(nid), g.nodes.__setitem__(nid, node)),
    )
    assert leaf == "t:ml-potentials/foundation-models"
    assert g.nodes["t:ml-potentials"] == {
        "kind": "topic",
        "label": "ML potentials",
        "parent": "",
        "depth": 1,
    }
    assert g.nodes[leaf]["parent"] == "t:ml-potentials" and g.nodes[leaf]["depth"] == 2
    assert pairs == [(leaf, "t:ml-potentials")]
    assert touched == ["t:ml-potentials", leaf]
    again, pairs2 = ensure_path(g, ["ML potentials", "Foundation models"])
    assert again == leaf and pairs2 == [] and len(g.nodes) == 2


def test_ensure_path_keeps_three_levels():
    g = Graph()
    leaf, _ = ensure_path(g, ["a", "b", "c", "d"])
    assert leaf == "t:a/b/c"
    assert len(g.nodes) == 3
    assert ensure_path(g, [])[0] is None


def test_merge_day_topic_path_links_work_and_creates_tree():
    g = Graph()
    it = _item(
        code_url="https://github.com/Foo/Bar",
        topic_path=["ML potentials", "Foundation models"],
    )
    delta = merge_day(g, "2026-12-01", "2026-12-01", [it])
    assert delta["day"] == "2026-12-01" and delta["folder"] == "2026-12-01"
    leaf = "t:ml-potentials/foundation-models"
    assert g.nodes["w:arxiv:2611.00001"]["topic"] == leaf
    assert "p:foo/bar" in g.nodes
    kinds = {(e["kind"], e["src"], e["dst"]) for e in g.edges}
    assert ("about", "w:arxiv:2611.00001", leaf) in kinds
    assert (
        "subtopic_of",
        leaf,
        "t:ml-potentials",
    ) in kinds
    assert ("uses", "w:arxiv:2611.00001", "p:foo/bar") in kinds
    assert {n["id"] for n in delta["nodes"]} == {
        "w:arxiv:2611.00001",
        "t:ml-potentials",
        leaf,
        "p:foo/bar",
    }
    assert len(delta["edges"]) == len(g.edges)
    w = g.nodes["w:arxiv:2611.00001"]
    assert w["first"] == "2026-12-01" and w["last"] == "2026-12-01"


def test_update_matched_by_url_makes_update_node():
    g = Graph()
    merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    upd = _item(
        title="Work A v2",
        novelty="update",
        whats_new="Adds X",
        url="https://arxiv.org/abs/2611.00001v2",
    )
    merge_day(g, "2026-12-05", "2026-12-05", [upd])
    works = [i for i, n in g.nodes.items() if i.startswith("w:")]
    assert works == ["w:arxiv:2611.00001"]
    w = g.nodes[works[0]]
    assert w["last"] == "2026-12-05" and w["first"] == "2026-12-01"
    u = g.nodes["u:arxiv:2611.00001:2026-12-05"]
    assert u["kind"] == "update" and u["label"] == "Adds X"
    assert {
        "kind": "updates",
        "src": "u:arxiv:2611.00001:2026-12-05",
        "dst": works[0],
        "day": "2026-12-05",
    } in g.edges
    assert all(e["src"] != e["dst"] for e in g.edges)


def test_update_by_prior_title_and_new_topic_links_work():
    g = Graph()
    merge_day(g, "2026-12-01", "2026-12-01", [_item(topic_path=["MLIP"])])
    upd = _item(
        title="Renamed",
        url="https://example.com/other",
        novelty="update",
        prior_title="Work A",
        topic_path=["Diffusion"],
    )
    merge_day(g, "2026-12-05", "2026-12-05", [upd])
    assert len([i for i in g.nodes if i.startswith("w:")]) == 1
    assert any(
        e["kind"] == "about" and e["src"] == "w:arxiv:2611.00001" and e["dst"] == "t:diffusion"
        for e in g.edges
    )
    assert g.nodes["w:arxiv:2611.00001"]["topic"] == "t:diffusion"
    assert g.nodes["u:arxiv:2611.00001:2026-12-05"]["label"] == "Renamed"


def test_unmatched_update_is_new_work():
    g = Graph()
    upd = _item(novelty="update", prior_title="Never seen")
    merge_day(g, "2026-12-05", "2026-12-05", [upd])
    assert list(g.nodes) == ["w:arxiv:2611.00001"]
    assert all(e["src"] != e["dst"] for e in g.edges)


def test_github_primary_no_self_uses_edge():
    g = Graph()
    merge_day(
        g,
        "2026-12-01",
        "2026-12-01",
        [_item("Tool", "https://github.com/a/x", code_url="https://github.com/a/x")],
    )
    assert not any(e["kind"] == "uses" for e in g.edges)


def test_sources_not_used_for_matching():
    g = Graph()
    shared = ["https://example.com/related"]
    merge_day(
        g,
        "2026-12-01",
        "2026-12-01",
        [
            _item("A", "https://arxiv.org/abs/2611.00001", sources=shared),
            _item("B", "https://arxiv.org/abs/2611.00002", sources=shared),
        ],
    )
    assert len([i for i in g.nodes if i.startswith("w:")]) == 2


def test_old_items_without_novelty_are_new():
    g = Graph()
    merge_day(
        g, "2026-12-01", "2026-12-01", [_item(), _item("Other", "https://arxiv.org/abs/2611.00009")]
    )
    assert len([i for i in g.nodes if i.startswith("w:")]) == 2
    assert not any(n["kind"] == "update" for n in g.nodes.values())


def test_merge_day_idempotent():
    g = Graph()
    it = _item(topic_path=["MLIP"], novelty="new")
    merge_day(g, "2026-12-01", "2026-12-01", [it])
    snap = json.dumps([g.nodes, g.edges], sort_keys=True)
    merge_day(g, "2026-12-01", "2026-12-01", [it])
    assert json.dumps([g.nodes, g.edges], sort_keys=True) == snap


def test_load_validates_shape(tmp_path):
    p = tmp_path / "g.json"
    for bad in (
        '{"nodes": {"a": 1}, "edges": []}',
        '{"nodes": {}, "edges": [{"kind": "about"}]}',
        '{"nodes": []}',
    ):
        p.write_text(bad, encoding="utf-8")
        with pytest.raises(GraphCorrupt):
            Graph.load(p)
    p.write_bytes(bytes([0xFF, 0xFE, 0x00, 0x62]))
    with pytest.raises(GraphCorrupt):
        Graph.load(p)


def test_tree_lines_counts_descendants_and_indents():
    g = Graph()
    merge_day(
        g,
        "2026-12-01",
        "2026-12-01",
        [
            _item("A", "https://arxiv.org/abs/2611.00001", topic_path=["MLIP", "Foundation"]),
            _item("B", "https://arxiv.org/abs/2611.00002", topic_path=["MLIP", "Foundation"]),
            _item("C", "https://arxiv.org/abs/2611.00003", topic_path=["MLIP"]),
            _item("D", "https://arxiv.org/abs/2611.00004", topic_path=["Molten salts"]),
        ],
    )
    assert tree_lines(g) == [
        "- MLIP (3 works)",
        "  - Foundation (2 works)",
        "- Molten salts (1 works)",
    ]
    assert tree_lines(Graph()) == []


def test_clear_topics_keeps_works_packages_updates():
    g = Graph()
    merge_day(
        g,
        "2026-12-01",
        "2026-12-01",
        [_item(code_url="https://github.com/Foo/Bar", topic_path=["MLIP", "Foundation"])],
    )
    merge_day(
        g,
        "2026-12-05",
        "2026-12-05",
        [_item(novelty="update", whats_new="X", topic_path=["MLIP"])],
    )
    clear_topics(g)
    assert not any(n["kind"] == "topic" for n in g.nodes.values())
    assert not any(e["kind"] in ("about", "subtopic_of") for e in g.edges)
    w = g.nodes["w:arxiv:2611.00001"]
    assert "topic" not in w
    assert "p:foo/bar" in g.nodes
    assert any(e["kind"] == "uses" for e in g.edges)
    assert "u:arxiv:2611.00001:2026-12-05" in g.nodes
    assert any(e["kind"] == "updates" for e in g.edges)


def test_old_flat_topics_create_no_topic_node():
    g = Graph()
    merge_day(g, "2026-12-01", "2026-12-01", [_item(topics=["mlip"])])
    assert not any(n["kind"] == "topic" for n in g.nodes.values())
    assert not any(e["kind"] == "about" for e in g.edges)


def test_same_work_twice_same_day_one_node_no_dup_edges():
    g = Graph()
    it = _item(topic_path=["MLIP"])
    merge_day(g, "2026-12-01", "2026-12-01", [it, dict(it)])
    assert len([i for i in g.nodes if i.startswith("w:")]) == 1
    keys = [(e["kind"], e["src"], e["dst"], e["day"]) for e in g.edges]
    assert len(keys) == len(set(keys))


def test_missing_and_empty_file_empty_graph(tmp_path):
    assert Graph.load(tmp_path / "nope.json").nodes == {}
    p = tmp_path / "empty.json"
    p.write_text("", encoding="utf-8")
    g = Graph.load(p)
    assert g.nodes == {} and g.edges == []


def test_corrupt_raises(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(GraphCorrupt):
        Graph.load(p)
    assert p.read_text(encoding="utf-8") == "{not json"


def test_round_trip(tmp_path):
    g = Graph()
    merge_day(g, "2026-12-01", "2026-12-01", [_item(topics=["mlip"])])
    p = tmp_path / "knowledge_graph.json"
    g.save(p)
    g2 = Graph.load(p)
    assert g2.nodes == g.nodes and g2.edges == g.edges
    assert not list(tmp_path.glob("*.tmp"))


def test_covered_lines_recent_first():
    g = Graph()
    merge_day(g, "2026-12-01", "2026-12-01", [_item("Old", "https://arxiv.org/abs/2611.00001")])
    merge_day(g, "2026-12-02", "2026-12-02", [_item("New", "https://arxiv.org/abs/2611.00002")])
    lines = covered_lines(g, 10)
    assert lines[0] == "- New (first covered 2026-12-02): https://arxiv.org/abs/2611.00002"
    assert lines[1].startswith("- Old")
    assert len(covered_lines(g, 1)) == 1


def _write_digest(root, name, items):
    d = root / name
    d.mkdir(parents=True)
    (d / "codex_result.json").write_text(
        json.dumps({"headline": "h", "overview": "o", "items": items}), encoding="utf-8"
    )


def test_rebuild_shared_github_one_work(tmp_path):
    _write_digest(
        tmp_path,
        "2026-12-01",
        [
            {
                "title": "Tool X",
                "kind": "code",
                "primary_url": "https://github.com/a/x",
                "sources": [{"title": "t", "url": "https://github.com/a/x/tree/main"}],
            }
        ],
    )
    _write_digest(
        tmp_path,
        "2026-12-02-2",
        [
            {
                "title": "Tool X is back",
                "kind": "code",
                "primary_url": "https://github.com/A/x.git",
                "novelty": "update",
                "prior_title": "Tool X",
                "sources": [],
            }
        ],
    )
    g = rebuild(tmp_path)
    works = {i: n for i, n in g.nodes.items() if i.startswith("w:")}
    assert len(works) == 1
    n = next(iter(works.values()))
    assert n["folders"] == ["2026-12-01", "2026-12-02-2"]
    assert n["first"] == "2026-12-01" and n["last"] == "2026-12-02"


def test_rebuild_missing_dir(tmp_path):
    assert rebuild(tmp_path / "none").nodes == {}
