# Knowledge Map Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop repeated news in digests and keep a cumulative map of covered works, topics and packages for the website.

**Architecture:** A new `radar.knowledge` module owns the map file and matching. The digest marks candidates that match covered works, gives Codex a "Covered before" list, drops `repeat` items, labels `update` items, then merges the day into the map and writes `graph_delta.json`.

**Tech Stack:** Python 3.12, existing Codex digest pipeline, pytest.

**Spec:** `docs/superpowers/specs/2026-12-03-knowledge-map-design.md`

## Global Constraints

- The map holds only public item fields (titles, URLs, topics, dates, folder names). Never post text, authors' private data, or anything from the field profile.
- Map file `cfg.data_dir / "knowledge_graph.json"`, written atomically (temp file + `os.replace`). A corrupt map is never overwritten silently: log and skip the merge.
- Knowledge failures never fail the digest: the digest stands without the filter or merge.
- Every new config key gets a `settings.SCHEMA` entry. Section `knowledge`: `enabled: bool = True`, `covered_limit: int = 300` (range 0..2000).
- Tests use temp dirs and fake Codex runners only.

## Review Focus

1. A map file that is missing, empty or corrupt. Expected: missing/empty -> empty map; corrupt -> digest runs without filter, map left untouched. Test in Task 1.
2. Codex marks every item `repeat`. Expected: the digest says "nothing new today" (summary written, no podcast, no build). Test in Task 2.
3. Codex marks an item `update` whose `prior_title` matches no covered work. Expected: treated as `new`. Test in Task 2.
4. The same work twice in one day's result. Expected: one node. Test in Task 1.
5. Old digests without `novelty`/`topics`. Expected: backfill treats every item as `new` with no topics. Test in Task 1.

---

### Task 1: Knowledge map module

**Files:** Create `src/radar/knowledge.py`; Test `tests/test_knowledge.py`.

**Interfaces (Produces):**
- `class Graph` (dataclass): `nodes: dict[str, dict]`, `edges: list[dict]`; `load(path) -> Graph` (raises `GraphCorrupt` on unreadable JSON), `save(path)`.
- `match_keys(urls: list[str], title: str) -> set[str]`: `arxiv:<id without version>`, `doi:<lowercased>`, `gh:<owner>/<repo>` (lowercased, `.git` and `/tree/...` stripped), `pypi:<name>`, `url:<host+path, no query/fragment, no trailing slash>`, `title:<lowercase, non-alphanumerics collapsed to one space, first 80 chars>`.
- `find_work(g, keys) -> str | None` (node id of a covered work sharing any key).
- `merge_day(g, day: str, folder: str, items: list[dict]) -> dict` returning the delta `{"day", "folder", "nodes": [...], "edges": [...]}`. Work node id `w:<first match key>`; topic id `t:<normalized topic>`; package id `p:<gh owner/repo or pypi name>`. Edges `{"kind": "about"|"uses"|"updates", "src", "dst", "day"}`, no duplicates.
- `covered_lines(g, limit) -> list[str]`: `"- <title> (first covered <date>): <main url>"`, most recent last-date first.
- `rebuild(digests_dir) -> Graph`: every folder's `codex_result.json` in date order; items without `novelty` are `new`.

- [ ] Step 1: tests — keys for arXiv (`https://arxiv.org/abs/2611.41399v2` -> `arxiv:2611.41399`), DOI, GitHub with `/tree/main/x`, title normalization; `find_work` hit/miss; `merge_day` new work + topics + package; an `update` item adds an `updates` edge and refreshes `last`; same work twice in one day -> one node; missing/empty file -> empty Graph; corrupt -> `GraphCorrupt`; `rebuild` over two temp digest folders with a shared GitHub URL -> one work node with both folders; round-trip save/load.
- [ ] Step 2: run, expect FAIL. Step 3: implement. Step 4: run, expect PASS; full suite + ruff.
- [ ] Step 5: commit `Knowledge map: covered works, topics and packages`.

### Task 2: Repeat filter in the digest

**Files:** Modify `src/radar/digest.py`, `prompts/codex_digest.md`, `src/radar/config.py`, `src/radar/settings.py`; Test `tests/test_digest_podcast.py`, `tests/test_knowledge_digest.py`.

**Interfaces:** Consumes Task 1. Produces `KnowledgeCfg(enabled=True, covered_limit=300)` on `Config.knowledge`; `CODEX_SCHEMA` item properties gain required `novelty` (enum new/update/repeat), `prior_title`, `whats_new`, `topics` (array of strings); `apply_novelty(result, graph) -> result` (moves `repeat` items to `result["repeats"]`, turns an `update` with no matching covered work into `new`).

- [ ] Step 1: tests —
  - the candidate block gets `- Links match covered work <title> (first covered <date>)` when a link matches;
  - the task has a `## Covered before` section capped at `covered_limit` lines, and the section is absent when the map is empty or knowledge is disabled;
  - `repeat` items are absent from summary.md and `sources.txt`, present under `repeats` in codex_result.json;
  - an `update` item renders `**Update on <prior_title>** (first covered <date>)` and a `What's new:` line;
  - all items `repeat` -> summary says "Nothing new today", `make_audio` and `after_codex` are not called;
  - an `update` with an unknown `prior_title` -> rendered as new;
  - a corrupt map file -> digest completes, no filter, map file bytes unchanged.
- [ ] Step 2: run, expect FAIL. Step 3: implement. The prompt gains one short paragraph telling Codex to compare each item with "Covered before" and the per-candidate match lines, and the four field definitions. Step 4: run, expect PASS; full suite + ruff.
- [ ] Step 5: commit `Digest: drop repeated work, label updates`.

### Task 3: Merge, delta file, rebuild command and panel

**Files:** Modify `src/radar/digest.py` (merge after the summary is written), `src/radar/cli.py` (`radar graph --rebuild`), `src/radar/ui/jobs.py`, `src/radar/ui/static/index.html` (Rebuild map button on the Digests tab), README (one short section). Test `tests/test_knowledge_digest.py`, `tests/test_ui.py`, `tests/test_cli*.py` as fits.

**Interfaces:** Consumes Tasks 1-2. After a digest: `merge_day` with the kept items, save the map, write `<folder>/graph_delta.json`. `radar graph --rebuild` writes the map from all digest folders and prints the node and edge counts.

- [ ] Step 1: tests — a digest run writes `graph_delta.json` and updates `knowledge_graph.json`; a second day with an `update` item adds one `updates` edge; merge failure leaves the digest intact; `radar graph --rebuild` over temp folders; the panel has a `graph-rebuild` job and a "Rebuild map" button on the Digests tab.
- [ ] Step 2: run, expect FAIL. Step 3: implement. Step 4: run, expect PASS; full suite + ruff.
- [ ] Step 5: commit `Knowledge map: daily merge, rebuild command and panel button`.

## After the tasks (controller)

Run `radar graph --rebuild` on the real digests, check the map holds MatCalc, MatInvent and the molecular-interactions paper once each, then brief the website session.
