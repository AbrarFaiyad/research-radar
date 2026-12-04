"""Reorganize the covered works into a topic tree with one Codex run."""

from __future__ import annotations

import datetime as dt
import json
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

from . import knowledge
from .config import Config
from .digest import codex_command, run_codex

CLASSIFY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["assignments"],
    "properties": {
        "assignments": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["work_id", "topic_path"],
                "properties": {
                    "work_id": {"type": "string"},
                    "topic_path": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 3,
                    },
                },
            },
        }
    },
}

RULES = (
    "Group these works into a topic tree for this reader: 6 to 8 core topics (broad areas "
    "of the field), each with subtopics, at most 3 levels in total. Every work gets exactly "
    "one path from core topic to most specific subtopic. Use short, plain topic names. Put a "
    "work only as deep as its topic needs."
)


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def _what_for(folder: Path, keys: set[str]) -> str:
    try:
        items = json.loads((folder / "codex_result.json").read_text(encoding="utf-8"))
        items = items.get("items") or []
    except (OSError, ValueError, AttributeError):
        return ""
    for item in items:
        if not isinstance(item, dict):
            continue
        urls = [u for u in (item.get("primary_url"), item.get("code_url")) if isinstance(u, str)]
        if keys & knowledge.match_keys(urls, item.get("title") or ""):
            return str(item.get("what") or "")[:300]
    return ""


def work_rows(cfg: Config, g: knowledge.Graph) -> list[dict]:
    rows = []
    for wid, node in g.nodes.items():
        if node.get("kind") != "work":
            continue
        keys = set(node.get("keys", []))
        what = ""
        for folder in node.get("folders", []):
            what = _what_for(cfg.digests_dir / folder, keys)
            if what:
                break
        rows.append(
            {
                "work_id": wid,
                "title": node.get("title") or node.get("label") or "",
                "url": node.get("url") or "",
                "what": what,
            }
        )
    return rows


def build_task(rows: list[dict], profile_text: str) -> str:
    lines = [profile_text.strip(), "", RULES, ""]
    for r in rows:
        lines.append(f"- {r['work_id']} | {_one_line(r['title'])} | {_one_line(r['what'])}")
    return "\n".join(lines) + "\n"


def classify(
    cfg: Config, runner: Callable[[list[str], str], None] | None = None
) -> tuple[int, int]:
    """Place every work in the map under a topic path; return (core topics, works placed)."""
    path = cfg.data_dir / "knowledge_graph.json"
    try:
        g = knowledge.Graph.load(path)
    except knowledge.GraphCorrupt as e:
        raise RuntimeError(f"knowledge map unreadable ({e})") from None
    rows = work_rows(cfg, g)
    if not rows:
        return 0, 0
    task = build_task(rows, cfg.field_profile_text())

    tmp = Path(tempfile.mkdtemp(prefix="topic-tree-"))
    try:
        schema_path = tmp / "classify_schema.json"
        schema_path.write_text(json.dumps(CLASSIFY_SCHEMA, indent=1), encoding="utf-8")
        out_path = tmp / "classify_result.json"
        cmd = [a for a in codex_command(cfg, tmp, schema_path, out_path) if a != "--search"]
        (runner or run_codex)(cmd, task)
        assignments = json.loads(out_path.read_text(encoding="utf-8")).get("assignments") or []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    today = dt.date.today().isoformat()
    knowledge.clear_topics(g)
    placed: set[str] = set()
    for a in assignments:
        if not isinstance(a, dict):
            continue
        wid, topic_path = a.get("work_id"), a.get("topic_path")
        if not isinstance(wid, str) or wid in placed or not isinstance(topic_path, list):
            continue
        if g.nodes.get(wid, {}).get("kind") != "work":
            continue
        leaf, pairs = knowledge.ensure_path(g, [p for p in topic_path if isinstance(p, str)])
        if leaf is None:
            continue
        for child, parent in pairs:
            g.edges.append({"kind": "subtopic_of", "src": child, "dst": parent, "day": today})
        knowledge.set_work_topic(g, wid, leaf)
        g.edges.append({"kind": "about", "src": wid, "dst": leaf, "day": today})
        placed.add(wid)

    core = sum(1 for n in g.nodes.values() if n.get("kind") == "topic" and n.get("depth") == 1)
    g.save(path)
    return core, len(placed)
