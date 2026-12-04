# Topic Tree for the Knowledge Map: design and plan

Date: 2026-12-04. Design approved by the owner on 2026-12-04.

## Problem

The blog's knowledge map is an unreadable flat pile: 49 works and 9 packages, with no topics. Past digests carry no topics, and the topics we do record are flat tags. The owner wants a clean map that opens on a few core topics; clicking one zooms in to its subtopics and works, with any number of levels.

## Design (approved)

- **Topic tree in the map.** Topic nodes form a tree: 6 to 8 core topics, up to 3 levels in total. A topic node is `t:<slug path>` (for example `t:ml-potentials/foundation-models`) with fields `kind: "topic"`, `label`, `parent` (the parent topic id, or "" for a core topic) and `depth` (1 to 3). An edge `subtopic_of` runs from each child topic to its parent. Every work has one `topic` field (its leaf topic id) and an `about` edge to that leaf.
- **Digest.** Codex sees the current tree as an indented outline and returns per item `topic_path`: 1 to 3 topic names from core to leaf. It reuses existing names exactly; it adds a branch only when nothing fits, and adds a new core topic only when the tree has fewer than 8. The flat `topics` field is removed.
- **Backfill and reorganize.** `radar graph --classify` sends every covered work (title, URL, and the short "what" from its digest) to Codex once. Codex returns a fresh tree and one path per work. The map's topic nodes and topic edges are replaced; works, packages and updates stay. The panel's Digests tab gets a Reorganize topics button.
- **Website.** A zoomable circle-packing map with a breadcrumb bar, Back/Esc, work cards, search and phone support (brief to the website session).

## Steps (each one small, tested, committed)

- **H1 — tree in the map module** (`src/radar/knowledge.py`, `tests/test_knowledge.py`): `topic_slug`, `ensure_path`, `set_work_topic`, `tree_lines`, `clear_topics`; `merge_day` reads `topic_path`.
- **H2 — digest places items** (`src/radar/digest.py`, `prompts/codex_digest.md`, tests): schema `topic_path` replaces `topics`; the task gets a "Topic tree" section.
- **H3 — classify command and button** (`src/radar/knowledge.py` or a new `src/radar/classify.py`, `src/radar/cli.py`, `src/radar/ui/jobs.py`, `src/radar/ui/static/index.html`, README): one Codex run, fake runner in tests.
