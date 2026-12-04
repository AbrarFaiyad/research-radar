"""Cumulative map of covered works, topics and packages.

Holds only public item fields (titles, urls, topics, dates, folder names).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

_PRIORITY = ("arxiv", "doi", "gh", "pypi", "url", "title")
_ARXIV = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([^\s?#]+?)(?:v\d+)?(?:\.pdf)?(?:[?#].*)?$", re.I)
MAX_DEPTH = 3


class GraphCorrupt(Exception):
    """The map file exists but cannot be read."""


@dataclass
class Graph:
    nodes: dict[str, dict] = field(default_factory=dict)
    edges: list[dict] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> Graph:
        path = Path(path)
        if not path.exists():
            return cls()
        try:
            text = path.read_text(encoding="utf-8")
            if not text.strip():
                return cls()
            data = json.loads(text)
            nodes, edges = data["nodes"], data["edges"]
            if not isinstance(nodes, dict) or not isinstance(edges, list):
                raise TypeError("bad shape")
            if not all(
                isinstance(n, dict) and "kind" in n and "label" in n for n in nodes.values()
            ):
                raise TypeError("bad node")
            if not all(isinstance(e, dict) and {"kind", "src", "dst"} <= e.keys() for e in edges):
                raise TypeError("bad edge")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise GraphCorrupt(f"{path}: {exc}") from exc
        return cls(nodes=nodes, edges=edges)

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps({"nodes": self.nodes, "edges": self.edges}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()[:80].strip()


def norm_topic(topic: str) -> str:
    return re.sub(r"\s+", " ", (topic or "").strip().lower())


def _url_keys(url: str) -> set[str]:
    keys: set[str] = set()
    url = (url or "").strip()
    if not url:
        return keys
    m = _ARXIV.search(url)
    if m:
        keys.add("arxiv:" + m.group(1).lower())
    parts = urlsplit(url if "//" in url else "//" + url)
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    if host in ("doi.org", "dx.doi.org") and path:
        keys.add("doi:" + path.lstrip("/").lower())
    segs = [s for s in path.split("/") if s]
    if host == "github.com" and len(segs) >= 2:
        repo = segs[1].removesuffix(".git")
        keys.add(f"gh:{segs[0].lower()}/{repo.lower()}")
    if host == "pypi.org" and len(segs) >= 2 and segs[0] in ("project", "p"):
        keys.add("pypi:" + segs[1].lower())
    if host:
        keys.add(f"url:{host}{path}")
    return keys


def match_keys(urls: list[str], title: str) -> set[str]:
    keys: set[str] = set()
    for u in urls:
        keys |= _url_keys(u)
    nt = _norm_title(title)
    if nt:
        keys.add("title:" + nt)
    return keys


def _best_key(keys: set[str]) -> str:
    return sorted(keys, key=lambda k: (_PRIORITY.index(k.split(":", 1)[0]), k))[0]


def find_work(g: Graph, keys: set[str]) -> str | None:
    for nid, node in g.nodes.items():
        if nid.startswith("w:") and keys & set(node.get("keys", [])):
            return nid
    return None


def _item_urls(item: dict) -> list[str]:
    urls = [item.get("primary_url"), item.get("code_url")]
    return [u for u in urls if isinstance(u, str) and u]


def topic_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", norm_topic(name)).strip("-")


def ensure_path(
    g: Graph, path: list[str], touch: Callable[[str, dict], None] | None = None
) -> tuple[str | None, list[tuple[str, str]]]:
    """Create the topic chain for `path`; return (leaf id, new (child, parent) pairs)."""
    names: list[tuple[str, str]] = []
    for raw in path:
        slug = topic_slug(raw)
        if slug:
            names.append((raw.strip(), slug))
    names = names[:MAX_DEPTH]
    slugs: list[str] = []
    pairs: list[tuple[str, str]] = []
    parent = ""
    for i, (raw, slug) in enumerate(names):
        slugs.append(slug)
        nid = "t:" + "/".join(slugs)
        if nid not in g.nodes:
            node = {
                "kind": "topic",
                "label": raw[:1].upper() + raw[1:],
                "parent": parent,
                "depth": i + 1,
            }
            if touch is not None:
                touch(nid, node)
            else:
                g.nodes[nid] = node
            if parent:
                pairs.append((nid, parent))
        parent = nid
    return (parent or None), pairs


def set_work_topic(g: Graph, work_id: str, leaf_id: str) -> None:
    g.nodes[work_id]["topic"] = leaf_id


def clear_topics(g: Graph) -> None:
    for nid in [i for i, n in g.nodes.items() if n.get("kind") == "topic"]:
        del g.nodes[nid]
    g.edges[:] = [e for e in g.edges if e["kind"] not in ("about", "subtopic_of")]
    for n in g.nodes.values():
        if n.get("kind") == "work":
            n.pop("topic", None)


def tree_lines(g: Graph) -> list[str]:
    topics = {i: n for i, n in g.nodes.items() if n.get("kind") == "topic"}
    if not topics:
        return []
    direct: dict[str, int] = {}
    for n in g.nodes.values():
        if n.get("kind") == "work" and n.get("topic") in topics:
            direct[n["topic"]] = direct.get(n["topic"], 0) + 1
    children: dict[str, list[str]] = {}
    roots: list[str] = []
    for nid, n in topics.items():
        parent = n.get("parent") or ""
        if parent in topics:
            children.setdefault(parent, []).append(nid)
        else:
            roots.append(nid)

    def count(nid: str) -> int:
        return direct.get(nid, 0) + sum(count(c) for c in children.get(nid, []))

    out: list[str] = []

    def emit(nids: list[str], indent: int) -> None:
        for nid in sorted(nids, key=lambda i: (-count(i), topics[i]["label"])):
            n = count(nid)
            unit = "work" if n == 1 else "works"
            out.append(f"{'  ' * indent}- {topics[nid]['label']} ({n} {unit})")
            emit(children.get(nid, []), indent + 1)

    emit(roots, 0)
    return out


def merge_day(g: Graph, day: str, folder: str, items: list[dict]) -> dict:
    touched: dict[str, dict] = {}
    new_edges: list[dict] = []
    seen = {(e["kind"], e["src"], e["dst"], e["day"]) for e in g.edges}

    def touch(nid: str, node: dict) -> None:
        g.nodes[nid] = node
        touched[nid] = node

    def edge(kind: str, src: str, dst: str) -> None:
        sig = (kind, src, dst, day)
        if src == dst or sig in seen:
            return
        seen.add(sig)
        e = {"kind": kind, "src": src, "dst": dst, "day": day}
        g.edges.append(e)
        new_edges.append(e)

    for item in items:
        title = item.get("title") or ""
        keys = match_keys(_item_urls(item), title)
        if not keys:
            continue
        wid = find_work(g, keys)
        is_update = item.get("novelty") == "update"
        if is_update and wid is None:
            wid = find_work(g, match_keys([], item.get("prior_title") or ""))
        if wid is None:
            wid = "w:" + _best_key(keys)
            node = {
                "kind": "work",
                "label": title,
                "title": title,
                "url": item.get("primary_url") or "",
                "keys": [],
                "first": day,
                "last": day,
                "folders": [],
            }
        else:
            node = g.nodes[wid]
            if is_update:
                uid = f"u:{wid[2:]}:{day}"
                label = item.get("whats_new") or title
                if uid not in g.nodes:
                    touch(uid, {"kind": "update", "label": label, "day": day, "folder": folder})
                edge("updates", uid, wid)
        node["keys"] = sorted(set(node["keys"]) | keys)
        if day > node["last"]:
            node["last"] = day
        if folder not in node["folders"]:
            node["folders"].append(folder)
        touch(wid, node)

        path = item.get("topic_path")
        if isinstance(path, list):
            leaf, pairs = ensure_path(g, [p for p in path if isinstance(p, str)], touch)
            for child, parent in pairs:
                edge("subtopic_of", child, parent)
            if leaf:
                set_work_topic(g, wid, leaf)
                edge("about", wid, leaf)

        for k in sorted(keys):
            if k.startswith(("gh:", "pypi:")) and wid != "w:" + k:
                name = k.split(":", 1)[1]
                pid = "p:" + name
                if pid not in g.nodes:
                    touch(pid, {"kind": "package", "label": name, "name": name})
                edge("uses", wid, pid)

    return {
        "day": day,
        "folder": folder,
        "nodes": [{"id": i, **n} for i, n in touched.items()],
        "edges": new_edges,
    }


def covered_lines(g: Graph, limit: int) -> list[str]:
    works = [n for i, n in g.nodes.items() if i.startswith("w:")]
    works.sort(key=lambda n: (n["last"], n["first"]), reverse=True)
    return [f"- {n['title']} (first covered {n['first']}): {n['url']}" for n in works[:limit]]


def carry_topics(old: Graph, new: Graph) -> None:
    """Keep the topic tree from `old` in `new`: topic nodes, subtopic_of edges, and the
    topic and about edge of every work present in both maps."""
    for nid, node in old.nodes.items():
        if node.get("kind") == "topic":
            new.nodes[nid] = dict(node)
    have = {(e["src"], e["dst"]) for e in new.edges if e["kind"] == "subtopic_of"}
    for e in old.edges:
        if e["kind"] == "subtopic_of" and (e["src"], e["dst"]) not in have:
            new.edges.append(dict(e))
            have.add((e["src"], e["dst"]))
    shared = [
        wid
        for wid, node in new.nodes.items()
        if node.get("kind") == "work" and old.nodes.get(wid, {}).get("kind") == "work"
    ]
    old_about: dict[str, list[dict]] = {}
    for e in old.edges:
        if e["kind"] == "about":
            old_about.setdefault(e["src"], []).append(e)
    placed = {w for w in shared if w in old_about or "topic" in old.nodes[w]}
    new.edges[:] = [e for e in new.edges if not (e["kind"] == "about" and e["src"] in placed)]
    for wid in placed:
        topic = old.nodes[wid].get("topic")
        if topic:
            new.nodes[wid]["topic"] = topic
        else:
            new.nodes[wid].pop("topic", None)
        new.edges.extend(dict(e) for e in old_about.get(wid, []) if e["dst"] in new.nodes)


def rebuild(digests_dir: Path) -> Graph:
    g = Graph()
    root = Path(digests_dir)
    if not root.is_dir():
        return g
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        f = folder / "codex_result.json"
        if not f.exists():
            continue
        try:
            items = json.loads(f.read_text(encoding="utf-8")).get("items") or []
        except (ValueError, AttributeError):
            continue
        merge_day(g, folder.name[:10], folder.name, [i for i in items if isinstance(i, dict)])
    return g
