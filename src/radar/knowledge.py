"""Cumulative map of covered works, topics and packages.

Holds only public item fields (titles, urls, topics, dates, folder names).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

_PRIORITY = ("arxiv", "doi", "gh", "pypi", "url", "title")
_ARXIV = re.compile(r"arxiv\.org/(?:abs|pdf|html)/([^\s?#]+?)(?:v\d+)?(?:\.pdf)?(?:[?#].*)?$", re.I)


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

        for raw in item.get("topics") or []:
            name = norm_topic(raw)
            if not name:
                continue
            tid = "t:" + name
            if tid not in g.nodes:
                touch(tid, {"kind": "topic", "label": name, "name": name})
            edge("about", wid, tid)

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
