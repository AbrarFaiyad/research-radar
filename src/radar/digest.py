"""Daily digest: Codex selects, sources, and summarizes the day's candidate posts.

The local model only pre-screens the feed. Every candidate it saved goes to Codex, which keeps
the 5 to 15 items with real impact, finds their primary sources and related coverage, and
writes the summary. Audio comes afterward from NotebookLM (see notebooklm.py).
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import knowledge
from .builds.select import HARDWARE
from .config import Config
from .db import Store

_S = {"type": "string"}
CODEX_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "overview", "items", "rejected", "podcast_focus"],
    "properties": {
        "headline": _S,
        "overview": _S,
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "post_ids",
                    "title",
                    "kind",
                    "authors",
                    "venue",
                    "primary_url",
                    "sources",
                    "what",
                    "how",
                    "why_it_matters",
                    "relevance",
                    "limitations",
                    "impact",
                    "confidence",
                    "code_url",
                    "license",
                    "hardware",
                    "novelty",
                    "prior_title",
                    "whats_new",
                    "topic_path",
                ],
                "properties": {
                    "post_ids": {"type": "array", "items": {"type": "integer"}},
                    "title": _S,
                    "kind": {
                        "type": "string",
                        "enum": [
                            "paper",
                            "preprint",
                            "dataset",
                            "model",
                            "software",
                            "news",
                            "article",
                            "other",
                        ],
                    },
                    "authors": _S,
                    "venue": _S,
                    "primary_url": _S,
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["title", "url"],
                            "properties": {"title": _S, "url": _S},
                        },
                    },
                    "what": _S,
                    "how": _S,
                    "why_it_matters": _S,
                    "relevance": _S,
                    "limitations": _S,
                    "impact": {"type": "string", "enum": ["high", "medium"]},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "code_url": _S,
                    "license": _S,
                    "hardware": {"type": "string", "enum": list(HARDWARE)},
                    "novelty": {"type": "string", "enum": ["new", "update", "repeat"]},
                    "prior_title": _S,
                    "whats_new": _S,
                    "topic_path": {"type": "array", "items": _S, "minItems": 1, "maxItems": 3},
                },
            },
        },
        "rejected": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["post_id", "reason"],
                "properties": {"post_id": {"type": "integer"}, "reason": _S},
            },
        },
        "podcast_focus": _S,
    },
}


@dataclass
class DigestResult:
    folder: Path
    summary_md: Path
    audio: Path | None
    kept: int
    reviewed: int


def _post_view(row) -> dict:
    links = json.loads(row["links"] or "[]")
    return {
        "post_id": row["id"],
        "author": row["author_name"],
        "screen_summary": row["summary"],
        "links": [link["url"] for link in links],
        "text": (row["text"] or "")[:2500],
    }


def build_codex_task(
    rows,
    profile: str,
    template: str,
    min_items: int,
    max_items: int,
    today: dt.date | None = None,
    reader: str = "a researcher in the field described below",
    graph: knowledge.Graph | None = None,
    covered_limit: int = 300,
) -> str:
    blocks = []
    for r in rows:
        v = _post_view(r)
        match = ""
        if graph is not None:
            wid = knowledge.find_work(graph, knowledge.match_keys(v["links"], ""))
            if wid:
                w = graph.nodes[wid]
                match = f"- Links match covered work {w['title']} (first covered {w['first']})\n"
        blocks.append(
            f"### Candidate {v['post_id']}\n"
            f"- Posted by: {v['author']}\n"
            f"- Screen summary: {v['screen_summary']}\n"
            f"- Links: {', '.join(v['links']) or 'none'}\n"
            f"{match}"
            f"- Post text:\n{v['text']}\n"
        )
    covered = ""
    lines = knowledge.covered_lines(graph, covered_limit) if graph is not None else []
    if lines:
        covered = "## Covered before\n\n" + "\n".join(lines) + "\n\n"
    tree = ""
    if graph is not None:
        tree_lines = knowledge.tree_lines(graph)
        if tree_lines:
            tree = "## Topic tree\n\n" + "\n".join(tree_lines) + "\n\n"
        else:
            tree = "## Topic tree\n\nThe tree is empty. Start it with core topics for this reader's field.\n\n"
    return template.format(
        tree=tree,
        covered=covered,
        today=(today or dt.date.today()).isoformat(),
        profile=profile.strip(),
        n=len(rows),
        reader=reader.strip(),
        min_items=min_items,
        max_items=max_items,
        items="\n".join(blocks),
    )


def codex_command(cfg: Config, folder: Path, schema_path: Path, out_path: Path) -> list[str]:
    exe = shutil.which(cfg.digest.codex_command) or cfg.digest.codex_command
    cmd = [exe]
    if cfg.digest.web_search:
        cmd.append("--search")
    cmd += [
        "exec",
        "-s",
        "read-only",
        "--skip-git-repo-check",
        "--ephemeral",
        "-C",
        str(folder),
        "--output-schema",
        str(schema_path),
        "-o",
        str(out_path),
    ]
    if cfg.digest.codex_model:
        cmd += ["-m", cfg.digest.codex_model]
    cmd.append("-")
    return cmd


def run_codex(cmd: list[str], task: str, timeout_s: int = 3600, attempts: int = 2) -> None:
    """Run Codex; one retry covers transient network or service errors."""
    for attempt in range(attempts):
        try:
            _run_codex_once(cmd, task, timeout_s)
            return
        except (RuntimeError, subprocess.TimeoutExpired):
            if attempt + 1 == attempts:
                raise


def _run_codex_once(cmd: list[str], task: str, timeout_s: int) -> None:
    proc = subprocess.run(
        cmd,
        input=task,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"codex exited {proc.returncode}: {proc.stderr[-2000:]}")


def _code_lines(p: dict) -> list[str]:
    code = (p.get("code_url") or "").strip()
    if not code:
        return []
    lic = (p.get("license") or "").strip()
    return [f"Code: <{code}>" + (f" · license: {lic}" if lic else ""), ""]


def apply_novelty(result: dict, graph: knowledge.Graph | None) -> dict:
    """Move matched repeats out of `items`; anything the map cannot back up counts as new.

    With no map (knowledge off or unreadable) every item is new: nothing is dropped.
    """
    items, repeats = [], list(result.get("repeats", []))
    for item in result.get("items", []):
        item = dict(item)
        item.pop("prior_first", None)
        novelty = item.get("novelty", "new")
        wid = None
        if graph is not None and novelty in ("update", "repeat"):
            urls = [u for u in (item.get("primary_url"), item.get("code_url")) if u]
            wid = knowledge.find_work(
                graph, knowledge.match_keys(urls, item.get("prior_title") or "")
            )
        if wid is None:
            item["novelty"] = "new"
        elif novelty == "repeat":
            repeats.append(item)
            continue
        else:
            item["prior_first"] = graph.nodes[wid]["first"]
        items.append(item)
    return {**result, "items": items, "repeats": repeats}


def _update_lines(p: dict) -> list[str]:
    if p.get("novelty") != "update":
        return []
    first = f" (first covered {p['prior_first']})" if p.get("prior_first") else ""
    out = [f"**Update on {p.get('prior_title', '')}**{first}", ""]
    if (p.get("whats_new") or "").strip():
        out += [f"What's new: {p['whats_new'].strip()}", ""]
    return out


def render_markdown(result: dict, day: str, reviewed: int) -> str:
    items = result.get("items", [])
    out = [
        f"# Research digest, {day}",
        "",
        f"**{result.get('headline', '').strip()}**",
        "",
        result.get("overview", "").strip(),
        "",
        f"*{len(items)} kept of {reviewed} candidate posts.*",
        "",
    ]
    for i, p in enumerate(items, start=1):
        src = f"<{p['primary_url']}>" if p["primary_url"].strip() else "Primary source not found."
        out += [
            f"## {i}. {p['title']}",
            *_update_lines(p),
            (
                f"*{p['authors']}* · {p['venue']} · {p['kind']} · impact: {p['impact']} · "
                f"confidence: {p['confidence']}  "
            ),
            src,
            "",
            *_code_lines(p),
            f"**What.** {p['what']}",
            "",
            f"**How.** {p['how']}",
            "",
            f"**Why it matters.** {p['why_it_matters']}",
            "",
            f"**For your work.** {p['relevance']}",
            "",
            f"**Limitations.** {p['limitations']}",
            "",
        ]
        extra = [s for s in p.get("sources", []) if s.get("url")]
        if extra:
            out += [
                "**More sources.** " + " · ".join(f"[{s['title']}]({s['url']})" for s in extra),
                "",
            ]
    return "\n".join(out) + "\n"


def source_urls(result: dict, limit: int = 40) -> list[str]:
    """Primary and supporting URLs, deduped, for NotebookLM website sources."""
    urls: list[str] = []
    for p in result.get("items", []):
        for u in [p.get("primary_url", "")] + [s.get("url", "") for s in p.get("sources", [])]:
            u = (u or "").strip()
            if u.startswith("http") and u not in urls:
                urls.append(u)
    return urls[:limit]


AudioMaker = Callable[[Path, dict], Path | None]


def run_digest(
    cfg: Config,
    store: Store,
    runner: Callable[[list[str], str], None] = run_codex,
    make_audio: AudioMaker | None = None,
    log: Callable[[str], None] = print,
    today: dt.date | None = None,
    after_codex: Callable[[Path, dict], None] | None = None,
) -> DigestResult | None:
    today = today or dt.date.today()
    rows = store.saved_posts(undigested_only=True, since_days=cfg.digest.backlog_days)
    rows = rows[: cfg.digest.max_candidates]
    if not rows:
        log("No new saved posts since the last digest.")
        return None
    log(f"sending {len(rows)} candidate posts to Codex for selection and research")

    folder = unique_folder(cfg.digests_dir, today.isoformat())
    template = (cfg.root / "prompts" / "codex_digest.md").read_text(encoding="utf-8")
    graph = _load_graph(cfg, log)
    task = build_codex_task(
        rows,
        cfg.field_profile_text(),
        template,
        cfg.digest.min_items,
        cfg.digest.max_items,
        today=today,
        reader=cfg.profile.reader,
        graph=graph,
        covered_limit=cfg.knowledge.covered_limit,
    )
    (folder / "codex_task.md").write_text(task, encoding="utf-8")
    schema_path = folder / "codex_schema.json"
    schema_path.write_text(json.dumps(CODEX_SCHEMA, indent=1), encoding="utf-8")
    out_path = folder / "codex_result.json"

    log("running Codex (web search on); this can take several minutes")
    runner(codex_command(cfg, folder, schema_path, out_path), task)
    result = json.loads(out_path.read_text(encoding="utf-8"))
    result = apply_novelty(result, graph)
    if result["repeats"] and not result["items"]:
        result["headline"] = "Nothing new today"
        result["overview"] = (
            f"Reviewed {len(rows)} candidate posts. Everything worth keeping "
            f"({len(result['repeats'])}) was already covered in earlier digests."
        )
        result["podcast_focus"] = ""
    out_path.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")

    summary_md = folder / "summary.md"
    summary_md.write_text(render_markdown(result, today.isoformat(), len(rows)), encoding="utf-8")
    (folder / "sources.txt").write_text("\n".join(source_urls(result)) + "\n", encoding="utf-8")

    # Codex judged every candidate (kept or rejected), so all of them are done. Recorded
    # before audio, so an audio failure never triggers a second Codex run.
    store.record_digest(today.isoformat(), str(folder), [r["id"] for r in rows])
    log(f"Codex kept {len(result.get('items', []))} of {len(rows)}")

    if graph is not None and result.get("items"):
        try:
            _merge_into_map(cfg, graph, folder, today.isoformat(), result["items"])
        except Exception as e:  # noqa: BLE001 - the map is optional; the digest stands
            log(f"knowledge map merge failed: {e}")

    if after_codex is not None and result.get("items"):
        try:
            after_codex(folder, result)
        except Exception as e:  # noqa: BLE001 - builds are optional; the digest stands
            log(f"post-Codex hook failed: {e}")

    audio = None
    if make_audio is not None and result.get("items"):
        try:
            audio = make_audio(folder, result)
        except Exception as e:  # noqa: BLE001 - audio is optional; the written digest stands
            log(f"audio failed: {e}. Retry with `radar podcast {folder.name}`.")
    return DigestResult(folder, summary_md, audio, len(result.get("items", [])), len(rows))


def _merge_into_map(
    cfg: Config, graph: knowledge.Graph, folder: Path, day: str, items: list[dict]
) -> None:
    delta = knowledge.merge_day(graph, day, folder.name, items)
    graph.save(cfg.data_dir / "knowledge_graph.json")
    (folder / "graph_delta.json").write_text(
        json.dumps(delta, indent=1, ensure_ascii=False), encoding="utf-8"
    )


def _load_graph(cfg: Config, log: Callable[[str], None]) -> knowledge.Graph | None:
    """The covered-works map, or None when knowledge is off or the file is unreadable."""
    if not cfg.knowledge.enabled:
        return None
    try:
        return knowledge.Graph.load(cfg.data_dir / "knowledge_graph.json")
    except knowledge.GraphCorrupt:
        log("knowledge map unreadable; running the digest without the repeat filter or merge")
        return None


def unique_folder(base: Path, name: str) -> Path:
    """data/digests/2026-11-19, then 2026-11-19-2, ... so a second run never overwrites."""
    folder, n = base / name, 2
    while folder.exists():
        folder, n = base / f"{name}-{n}", n + 1
    folder.mkdir(parents=True)
    return folder
