"""Optional article for each digest item, written by a writer you pick and in a layout you define.

Off by default (`[articles] writer = "none"`). Writers: `codex` and `ollama` ship with Radar.
Any other name is a Python file in `config/local_writers/` (gitignored, never part of the shared
code): see `load_writer`. The layout is the `sections` setting, one line per section:

    key | Label | words min-max | sentences min-max | what to write

The prompt, the format check and the saved file all follow that layout. Only each item's public
fields go to the writer: relevance notes and post ids never do, and a prompt that contains one of
your private markers is refused. The result is saved as `articles.json` in the digest folder:
a list of {title, basis, sections: [{key, label, text}]}.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Config

BUILTIN_WRITERS = ("codex", "ollama")
BASES = ("full_text", "abstract", "stored_text")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
RESERVED_KEYS = {"title", "basis", "sections"}
PUBLIC_FIELDS = (
    "title",
    "kind",
    "venue",
    "primary_url",
    "finding",
    "whats_new",
    "novelty",
    "limitations",
)
ROUNDS = 3


class ArticleError(RuntimeError):
    pass


@dataclass(frozen=True)
class Section:
    key: str
    label: str
    words: tuple[int, int]
    sentences: tuple[int, int]
    hint: str


@dataclass(frozen=True)
class Writer:
    name: str
    label: str
    can_browse: bool  # False: the writer cannot open links, so every basis is stored_text
    ask: Callable[[Config, str, float], str]  # (cfg, prompt, timeout in seconds) -> reply


def _range(text: str, what: str, line: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+))?\s*", text)
    if not m:
        raise ArticleError(f"section line has a bad {what} range: {line!r}")
    lo = int(m.group(1))
    hi = int(m.group(2) or lo)
    if lo > hi or hi < 1:
        raise ArticleError(f"section line has a bad {what} range: {line!r}")
    return lo, hi


def parse_sections(lines: list[str]) -> list[Section]:
    """`key | Label | words | sentences | what to write` per line. Raises ArticleError."""
    out: list[Section] = []
    for line in lines:
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 5 or not all(parts):
            raise ArticleError(
                f"section line needs 5 parts (key | Label | words | sentences | what to write): {line!r}"
            )
        key, label, words, sents, hint = parts
        if not NAME_RE.match(key) or key in RESERVED_KEYS:
            raise ArticleError(
                f"section key must be lower-case letters, digits or _ (not title, basis, sections): {key!r}"
            )
        if any(s.key == key for s in out):
            raise ArticleError(f"section key repeated: {key}")
        out.append(
            Section(key, label, _range(words, "words", line), _range(sents, "sentence", line), hint)
        )
    if not out:
        raise ArticleError("the layout has no sections")
    return out


def _words(text: str) -> int:
    return len(text.split())


def _sentences(text: str) -> int:
    return len(re.findall(r"[^.!?]+[.!?]+(?=\s|$)", text))


def check_articles(
    items: list[dict], articles: object, sections: list[Section], max_words: int
) -> list[str]:
    """Problems in a writer's reply against the layout; empty when it conforms."""
    if not isinstance(articles, list):
        return ["reply must be a JSON array"]
    errs: list[str] = []
    if len(articles) != len(items):
        errs.append(f"expected {len(items)} articles, found {len(articles)}")
    want = sorted(["title", "basis", *[s.key for s in sections]])
    min_total = sum(s.words[0] for s in sections)
    for i, a in enumerate(articles):
        at = f"#{i + 1}"
        if not isinstance(a, dict):
            errs.append(f"{at} must be an object")
            continue
        if sorted(a) != want:
            errs.append(f"{at} keys must be exactly: {', '.join(want)}")
        if i < len(items) and a.get("title") != items[i].get("title", ""):
            errs.append(f"{at} title does not match the item")
        total = 0
        for s in sections:
            t = a.get(s.key)
            if not isinstance(t, str):
                errs.append(f"{at} {s.key} must be a string")
                continue
            if re.search(r"https?:|www\.|[*_`#\[\]]|\n", t):
                errs.append(f"{at} {s.key} has a link, markdown or line break")
            w, n = _words(t), _sentences(t)
            total += w
            if not s.words[0] <= w <= s.words[1]:
                errs.append(f"{at} {s.key} is {w} words ({s.words[0]} to {s.words[1]})")
            if not s.sentences[0] <= n <= s.sentences[1]:
                errs.append(
                    f"{at} {s.key} has {n} sentences ({s.sentences[0]} to {s.sentences[1]})"
                )
        if not min_total <= total <= max_words:
            errs.append(f"{at} total is {total} words ({min_total} to {max_words})")
        if a.get("basis") not in BASES:
            errs.append(f"{at} basis must be {', '.join(BASES)}")
    return errs


def to_saved(articles: list[dict], sections: list[Section]) -> list[dict]:
    return [
        {
            "title": a["title"],
            "basis": a["basis"],
            "sections": [{"key": s.key, "label": s.label, "text": a[s.key]} for s in sections],
        }
        for a in articles
    ]


def public_items(result: dict) -> list[dict]:
    """The kept items with only the fields that may leave the machine."""
    return [{k: it.get(k, "") for k in PUBLIC_FIELDS} for it in result.get("items", [])]


def build_prompt(
    cfg: Config,
    sections: list[Section],
    items: list[dict],
    can_browse: bool,
    problems: list[str] | None = None,
    previous: str = "",
) -> str:
    keys = ", ".join(["title", *[s.key for s in sections], "basis"])
    rules = "\n".join(
        f"- {s.key} ({s.label}): {s.hint}. {s.words[0]} to {s.words[1]} words, "
        f"{s.sentences[0]} to {s.sentences[1]} sentence(s)."
        for s in sections
    )
    if can_browse:
        basis = (
            "basis: full_text if you read the body of the paper or release notes, abstract if you "
            "read only the abstract or a landing page, stored_text if you could open nothing and "
            "used only the item fields. Never claim more than you read. arXiv items have "
            "arxiv.org/html/<id> and arxiv.org/pdf/<id>; try them before settling for abstract."
        )
    else:
        basis = (
            "basis: always stored_text. You cannot open links, so use only the item fields "
            "below and invent nothing."
        )
    text = (
        "Write one short article per item below. Reply with ONE JSON array in a ```json block "
        f"and nothing else. One object per item, same order, exactly these keys: {keys}.\n"
        "title: copy the item's title exactly.\n"
        f"{rules}\n"
        f"Total across the sections: at most {cfg.articles.max_words} words.\n"
        f"{basis}\n"
        f"Style: {cfg.articles.style}\n"
        "Every number and claim must come from the source you read or from the item fields. "
        "Copy numbers exactly. Do not invent results. No links, no markdown, no line breaks "
        "inside a string.\n"
        f"\nItems:\n{json.dumps(items, ensure_ascii=False, indent=1)}\n"
    )
    if problems:
        text += (
            "\nYour previous reply failed these checks:\n"
            + "\n".join(problems[:40])
            + f"\nPrevious reply:\n{previous}\nReply again with the full corrected JSON array.\n"
        )
    return text


def parse_reply(text: str) -> object:
    """The JSON in a reply: a fenced block, the whole reply, or the reply with stray
    backticks around it (a chat page can render a code block as inline code)."""
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    candidates = [fenced.group(1)] if fenced else []
    candidates += [text, text.strip("`").strip()]
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    end = max(text.rfind("}"), text.rfind("]"))
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for raw in candidates:
        try:
            return json.loads(raw)
        except ValueError:
            continue
    raise ArticleError("reply was not valid JSON")


# --- writers ---------------------------------------------------------------------------


def _ask_codex(cfg: Config, prompt: str, timeout_s: float) -> str:
    exe = shutil.which(cfg.digest.codex_command) or cfg.digest.codex_command
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "reply.txt"
        cmd = [exe]
        if cfg.digest.web_search:
            cmd.append("--search")
        cmd += ["exec", "-s", "read-only", "--skip-git-repo-check", "--ephemeral"]
        cmd += ["-C", tmp, "-o", str(out)]
        if cfg.digest.codex_model:
            cmd += ["-m", cfg.digest.codex_model]
        cmd.append("-")
        try:
            proc = subprocess.run(
                cmd,
                input=prompt,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=timeout_s,
                check=False,
            )
        except FileNotFoundError as e:
            raise ArticleError(f"command not found: {cfg.digest.codex_command}") from e
        except subprocess.TimeoutExpired as e:
            raise ArticleError("Codex did not answer in time") from e
        if proc.returncode != 0:
            raise ArticleError(f"codex exited {proc.returncode}")
        return out.read_text(encoding="utf-8") if out.exists() else proc.stdout


def _ask_ollama(cfg: Config, prompt: str, timeout_s: float) -> str:
    payload = {
        "model": cfg.llm.model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0, "num_ctx": cfg.llm.num_ctx},
        "messages": [{"role": "user", "content": prompt}],
    }
    try:
        r = httpx.post(
            f"{cfg.llm.host.rstrip('/')}/api/chat",
            json=payload,
            timeout=timeout_s,
        )
        r.raise_for_status()
        return r.json()["message"]["content"]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        raise ArticleError("the local model did not answer") from e


BUILTINS = {
    "codex": Writer("codex", "Codex (can read sources)", True, _ask_codex),
    "ollama": Writer("ollama", "Local model (Ollama, stored text only)", False, _ask_ollama),
}


def local_writer_dir(root: Path) -> Path:
    return root / "config" / "local_writers"


def writer_names(root: Path) -> tuple[str, ...]:
    """`none`, the built-in writers, and one name per file in config/local_writers/. Only file
    names are read here; a local writer's code runs only when it is selected and used."""
    found = []
    d = local_writer_dir(root)
    if d.is_dir():
        found = sorted(p.stem for p in d.glob("*.py") if NAME_RE.match(p.stem))
    return ("none", *BUILTIN_WRITERS, *[n for n in found if n not in BUILTIN_WRITERS])


def selector_names(root: Path) -> tuple[str, ...]:
    """Who can select the digest: codex, or a file in config/local_writers/. The local model
    cannot read sources, so it is not offered."""
    return ("codex", *[n for n in writer_names(root) if n not in ("none", *BUILTIN_WRITERS)])


def load_writer(cfg: Config, name: str | None = None) -> Writer:
    """A built-in writer, or the Python file config/local_writers/<name>.py. A local writer file
    defines `ask(prompt: str, timeout_s: float) -> str` and may define `LABEL` and
    `CAN_BROWSE` (default True). It is your own code, kept out of version control."""
    name = name or cfg.articles.writer
    if name in BUILTINS:
        return BUILTINS[name]
    path = local_writer_dir(cfg.root) / f"{name}.py"
    if not NAME_RE.match(name) or not path.is_file():
        raise ArticleError(f"no article writer named {name!r}")
    spec = importlib.util.spec_from_file_location(f"radar_local_writer_{name}", path)
    if spec is None or spec.loader is None:
        raise ArticleError(f"could not load local writer {name!r}")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001 - a user's own file: report, do not crash the run
        raise ArticleError(f"local writer {name!r} failed to load: {e.__class__.__name__}") from e
    ask = getattr(mod, "ask", None)
    if not callable(ask):
        raise ArticleError(f"local writer {name!r} has no ask(prompt, timeout_s) function")
    return Writer(
        name,
        str(getattr(mod, "LABEL", name)),
        bool(getattr(mod, "CAN_BROWSE", True)),
        lambda c, prompt, timeout_s: ask(prompt, timeout_s),
    )


def write_articles(cfg: Config, folder: Path, writer: Writer | None = None) -> dict:
    """Write `articles.json` for a digest folder. Raises ArticleError on any failure."""
    if cfg.articles.writer == "none" and writer is None:
        raise ArticleError("article writer is off")
    writer = writer or load_writer(cfg)
    sections = parse_sections(cfg.articles.sections)
    result = json.loads((folder / "codex_result.json").read_text(encoding="utf-8"))
    items = public_items(result)
    if not items:
        raise ArticleError("the digest has no items")
    prompt = build_prompt(cfg, sections, items, writer.can_browse)
    for marker in cfg.profile.private_markers:
        if marker and marker.lower() in prompt.lower():
            raise ArticleError("prompt contains a private marker")
    problems: list[str] = []
    for round_no in range(1, ROUNDS + 1):
        try:
            reply = writer.ask(cfg, prompt, cfg.articles.timeout_min * 60)
        except ArticleError:
            raise
        except Exception as e:  # noqa: BLE001 - a local writer is your own code: report, do not crash
            raise ArticleError(f"writer {writer.name} failed: {e}") from e
        articles: object = None
        try:
            articles = parse_reply(reply)
            if not writer.can_browse and isinstance(articles, list):
                for a in articles:
                    if isinstance(a, dict):
                        a["basis"] = "stored_text"  # nothing was opened, whatever the model said
            problems = check_articles(items, articles, sections, cfg.articles.max_words)
        except ArticleError as e:
            problems = [str(e)]
        if not problems:
            saved = to_saved(articles, sections)  # type: ignore[arg-type]
            out = folder / "articles.json"
            out.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + "\n", "utf-8")
            return {
                "folder": folder.name,
                "articles": len(items),
                "rounds": round_no,
                "writer": writer.name,
            }
        shown = json.dumps(articles, ensure_ascii=False) if articles is not None else reply[:4000]
        prompt = build_prompt(cfg, sections, items, writer.can_browse, problems, shown)
    raise ArticleError(f"articles failed the format check after {ROUNDS} rounds ({len(problems)})")
