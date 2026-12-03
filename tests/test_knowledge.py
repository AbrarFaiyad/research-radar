import json

import pytest

from radar.knowledge import (
    Graph,
    GraphCorrupt,
    covered_lines,
    find_work,
    match_keys,
    merge_day,
    rebuild,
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


def test_merge_day_new_work_topics_package():
    g = Graph()
    it = _item(
        code_url="https://github.com/Foo/Bar",
        sources=["https://pypi.org/project/barpkg/"],
        topics=["  Foundation  Potentials ", "MLIP"],
    )
    delta = merge_day(g, "2026-12-01", "2026-12-01", [it])
    assert delta["day"] == "2026-12-01" and delta["folder"] == "2026-12-01"
    assert "w:arxiv:2611.00001" in g.nodes
    assert "t:foundation potentials" in g.nodes
    assert "t:mlip" in g.nodes
    assert "p:foo/bar" in g.nodes
    assert "p:barpkg" in g.nodes
    kinds = {(e["kind"], e["dst"]) for e in g.edges}
    assert ("about", "t:mlip") in kinds
    assert ("uses", "p:foo/bar") in kinds
    assert {n["id"] if "id" in n else n for n in delta["nodes"]}
    assert len(delta["edges"]) == len(g.edges)
    w = g.nodes["w:arxiv:2611.00001"]
    assert w["first"] == "2026-12-01" and w["last"] == "2026-12-01"


def test_update_item_adds_updates_edge_and_refreshes_last():
    g = Graph()
    merge_day(g, "2026-12-01", "2026-12-01", [_item()])
    upd = _item(title="Work A v2", novelty="update", prior_title="Work A",
                url="https://arxiv.org/abs/2611.00001v2")
    merge_day(g, "2026-12-05", "2026-12-05", [upd])
    works = [i for i, n in g.nodes.items() if i.startswith("w:")]
    assert len(works) == 1
    assert g.nodes[works[0]]["last"] == "2026-12-05"
    assert g.nodes[works[0]]["first"] == "2026-12-01"
    assert any(e["kind"] == "updates" and e["src"] == works[0] for e in g.edges)


def test_same_work_twice_same_day_one_node_no_dup_edges():
    g = Graph()
    it = _item(topics=["mlip"])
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
    _write_digest(tmp_path, "2026-12-01", [
        {"title": "Tool X", "kind": "code", "primary_url": "https://github.com/a/x",
         "sources": [{"title": "t", "url": "https://github.com/a/x/tree/main"}]}])
    _write_digest(tmp_path, "2026-12-02-2", [
        {"title": "Tool X is back", "kind": "code", "primary_url": "https://github.com/A/x.git",
         "novelty": "update", "prior_title": "Tool X", "sources": []}])
    g = rebuild(tmp_path)
    works = {i: n for i, n in g.nodes.items() if i.startswith("w:")}
    assert len(works) == 1
    n = next(iter(works.values()))
    assert n["folders"] == ["2026-12-01", "2026-12-02-2"]
    assert n["first"] == "2026-12-01" and n["last"] == "2026-12-02"


def test_rebuild_missing_dir(tmp_path):
    assert rebuild(tmp_path / "none").nodes == {}
