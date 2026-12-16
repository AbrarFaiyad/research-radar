"""Choose who selects and summarizes the day's digest: Codex (default) or another writer.

`[digest] selector = "codex"` keeps the built-in Codex run. Any other value names a writer
from `radar.articles` (a file in `config/local_writers/`, your own code). The writer gets the
same task Codex gets plus the JSON schema of the result, and its reply must match that schema,
or it is sent back with the problems (up to ROUNDS times).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from . import articles
from .articles import ArticleError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .config import Config

ROUNDS = 3


def check_schema(value: Any, schema: dict, at: str = "result") -> list[str]:
    """Problems in `value` against the subset of JSON Schema the digest uses: type, enum,
    required, properties, additionalProperties and array items."""
    kind = schema.get("type")
    errs: list[str] = []
    if kind == "object":
        if not isinstance(value, dict):
            return [f"{at} must be an object"]
        for key in schema.get("required", []):
            if key not in value:
                errs.append(f"{at} is missing {key}")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errs.append(f"{at} has an unexpected key {key}")
        for key, sub in props.items():
            if key in value:
                errs += check_schema(value[key], sub, f"{at}.{key}")
    elif kind == "array":
        if not isinstance(value, list):
            return [f"{at} must be an array"]
        for i, item in enumerate(value):
            errs += check_schema(item, schema.get("items", {}), f"{at}[{i}]")
    elif kind == "string":
        if not isinstance(value, str):
            return [f"{at} must be a string"]
    elif kind == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
        return [f"{at} must be an integer"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{at} must be one of {', '.join(map(str, schema['enum']))}")
    return errs


def run_selector(
    cfg: Config,
    task: str,
    schema: dict,
    out_path: Path,
    log: Callable[[str], None] = print,
) -> None:
    """Run the chosen writer on the digest task and write its schema-valid result to out_path."""
    writer = articles.load_writer(cfg, cfg.digest.selector)
    prompt = (
        task + "\n\n## Output format\n\nReply with ONE JSON object in a ```json block and nothing "
        "else. It must match this JSON schema exactly, with no extra keys:\n"
        + json.dumps(schema, indent=1)
        + "\n"
    )
    problems: list[str] = []
    for round_no in range(1, ROUNDS + 1):
        log(f"asking {writer.label} (round {round_no}); this can take several minutes")
        try:
            reply = writer.ask(cfg, prompt, cfg.digest.selector_timeout_min * 60)
        except ArticleError:
            raise
        except Exception as e:  # noqa: BLE001 - a local writer is your own code
            raise ArticleError(f"writer {writer.name} failed: {e}") from e
        try:
            result = articles.parse_reply(reply)
            problems = check_schema(result, schema)
        except ArticleError as e:
            result, problems = None, [str(e)]
        if not problems:
            out_path.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
            return
        log(f"reply failed {len(problems)} check(s); asking again")
        shown = json.dumps(result, ensure_ascii=False) if result is not None else reply[:4000]
        prompt = (
            task + "\n\n## Output format\n\nReply with ONE JSON object in a ```json block matching "
            "this JSON schema, with no extra keys:\n"
            + json.dumps(schema, indent=1)
            + "\n\nYour previous reply failed these checks:\n"
            + "\n".join(problems[:40])
            + f"\n\nPrevious reply:\n{shown}\n\nReply again with the full corrected object.\n"
        )
    raise ArticleError(f"the digest reply failed the schema check after {ROUNDS} rounds")
