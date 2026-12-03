# Knowledge map and repeat filter: design

Date: 2026-12-03. Status: approved by the owner on 2026-12-03.

## Problem

Digests repeat work that an earlier digest already covered. MatCalc appeared on 2026-12-01 and 2026-12-03, MatInvent on 2026-12-02 and 2026-12-03, and "Highly accurate first-principles models of molecular interactions" on 2026-12-01 and 2026-12-02. The repeat filter works per LinkedIn post only. A second person posting about the same paper creates a new candidate, and Codex never sees earlier digests.

## Intent

A work covered once is not covered again unless something new happened. Every covered work, its topics and its package go into one cumulative knowledge map. The blog shows that map in an easily visible place, and an update shows as a new connection in the map.

## Goals

- A repeat with nothing new never reaches a digest, its podcast or its email.
- An update stays, labelled "Update on <work> (first covered <date>)", with one "What's new" line.
- One cumulative map of works, topics and packages, kept on the PC and read by the website import.
- The map holds only public item fields.

## Non-goals

- Deduplicating the raw feed scan (posts are still saved; the filter acts at digest time).
- Editing the map by hand in the panel.

## Approaches considered

- **Code match only.** Cheap and predictable, but misses the same work reported with different links.
- **Codex judgement only.** Sees meaning, but has no memory of earlier digests and can be inconsistent.
- **Both (chosen).** A code pre-check marks candidates whose links match a covered work. Codex also gets a compact list of covered works and labels each item `new`, `update` or `repeat`. The owner approved this on 2026-12-03.

## Design

### Map file

`data/knowledge_graph.json` (under `cfg.data_dir`), written atomically. Nodes have an id, a kind (`work`, `topic`, `package`), a label, and for works: first and last digest dates, the digest folders, and public URLs (primary, code). Edges have a kind: `about` (work to topic), `uses` (work to package), `updates` (an update digest entry to its work). Each digest folder gets `graph_delta.json` with the nodes and edges that day added.

### Matching

A work's match keys come from its public URLs: arXiv id, DOI, GitHub owner/repo, PyPI project, else the normalized URL; plus a normalized title. A candidate or item matches a covered work when any key is shared.

### Digest flow

1. Before Codex: each candidate block gets a line "Links match covered work <title> (first covered <date>)" when its links match.
2. The Codex task gets a "Covered before" section: one line per covered work (title, first date, main URL), most recent first, capped at 300 lines.
3. Codex returns per item: `novelty` (`new` | `update` | `repeat`), `prior_title` (the covered work's title, or empty), `whats_new` (one sentence, empty unless `update`), and `topics` (2 to 5 short topic names).
4. After Codex: `repeat` items are removed from the result before the summary, podcast and build use it; they are kept in `codex_result.json` under `repeats` for transparency. `update` items render with the label and the "What's new" line.
5. The map merges the day's kept items: new works become nodes; updates add an `updates` edge and refresh the work's last date; topics and packages become nodes with edges.

### Backfill and settings

`radar graph --rebuild` builds the map from every existing digest folder. Settings (panel): `knowledge.enabled` (default on) and `knowledge.covered_limit` (default 300). A Rebuild map button sits on the Digests tab.

### Website

The website session gets a brief: an interactive map near the top of the blog index, built from `knowledge_graph.json`; each day's post highlights that day's `graph_delta.json`. Whitelisted fields only. Pushes need the owner's OK in that chat.

## Left to the builder

Topic name normalization details, and the map's JSON field names beyond those above.
