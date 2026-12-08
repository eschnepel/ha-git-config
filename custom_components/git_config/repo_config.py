"""The optional `.ha-git-config.yaml` in the configuration directory."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import logging
from pathlib import Path
import re
from typing import Any

import yaml

from .const import CONFIG_FILE, KEY_APPLY_IGNORE

_LOGGER = logging.getLogger(__name__)


def normalize_pattern(raw: str) -> str:
    """Validate one glob pattern for repo-relative paths."""
    pattern = raw.strip().replace("\\", "/")
    if not pattern or pattern.startswith("/") or ".." in pattern.split("/"):
        raise ValueError("pattern must be a non-empty relative path glob")
    return pattern


def _load(path: Path) -> dict[str, Any]:
    """Return the file's mapping; raise ValueError if it exists but is unusable."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as err:
        raise ValueError(f"{CONFIG_FILE} cannot be read: {err}") from err
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{CONFIG_FILE} must contain a mapping")
    return data


def read_apply_ignore(path: Path) -> list[str]:
    """Return the Apply Ignore patterns; an unusable file ignores nothing."""
    try:
        raw = _load(path).get(KEY_APPLY_IGNORE) or []
    except ValueError as err:
        _LOGGER.warning("%s", err)
        return []
    if not isinstance(raw, list):
        _LOGGER.warning("%s: %s must be a list", CONFIG_FILE, KEY_APPLY_IGNORE)
        return []
    patterns: list[str] = []
    for item in raw:
        try:
            patterns.append(normalize_pattern(str(item)))
        except ValueError:
            _LOGGER.warning("%s: ignoring invalid pattern %r", CONFIG_FILE, item)
    return list(dict.fromkeys(patterns))


def write_apply_ignore(path: Path, patterns: list[str]) -> None:
    """Store the patterns, keeping any other keys; remove the file if it ends empty."""
    data = _load(path)
    if patterns:
        data[KEY_APPLY_IGNORE] = patterns
    else:
        data.pop(KEY_APPLY_IGNORE, None)
    if data:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
        )
    else:
        path.unlink(missing_ok=True)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    body = pattern.rstrip("/")
    out: list[str] = []
    i = 0
    while i < len(body):
        if body.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif body.startswith("**", i):
            out.append(".*")
            i += 2
        elif body[i] == "*":
            out.append("[^/]*")
            i += 1
        elif body[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(body[i]))
            i += 1
    # Like .gitignore: without a slash the pattern matches at any depth, and a
    # match on a directory covers everything below it.
    prefix = "" if "/" in body else "(?:.*/)?"
    return re.compile(f"{prefix}{''.join(out)}(?:/.*)?")


def build_matcher(patterns: Iterable[str]) -> Callable[[str], bool]:
    """Return a predicate for repo-relative paths that Apply skips.

    The settings file itself always matches, as an implicit entry.
    """
    regexes = [_glob_to_regex(p) for p in patterns]
    return lambda path: path == CONFIG_FILE or any(r.fullmatch(path) for r in regexes)
