"""Which tagged standards files a project takes: files' `applies:` tags and the brief's `Standards:` line."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

#: The tag every file that is for what people see or read carries; brand.md has it without saying so.
HUMAN_FACING = "human-facing"
#: A name in a brief's `Standards:` line that selects only the untagged files.
BASE = "base"
_PREAMBLE = re.compile(r"^## ", re.MULTILINE)
_APPLIES = re.compile(r"^applies:[ \t]*(.*?)[ \t]*$", re.MULTILINE | re.IGNORECASE)
_LINE = re.compile(r"^Standards:[ \t]*(.*?)[ \t]*$", re.MULTILINE | re.IGNORECASE)


def _split(value: str) -> list[str]:
    names = (part.strip().lower().removesuffix(".md") for part in value.split(","))
    return [name for name in names if name]


def _strip_fences(brief: str) -> str:
    """Return `brief` without its fenced code blocks (``` or ~~~), where a `Standards:` line is an example."""
    kept, fence = [], ""
    for line in brief.splitlines(keepends=True):
        marker = line.lstrip()[:3]
        if fence:
            if marker == fence:
                fence = ""
        elif marker in ("```", "~~~"):
            fence = marker
        else:
            kept.append(line)
    return "".join(kept)


def read_tags(name: str, text: str) -> frozenset[str]:
    """Return a file's tags: those on `applies:` lines before its first rule, and brand.md's own."""
    found = {tag for line in _APPLIES.findall(_PREAMBLE.split(text, maxsplit=1)[0]) for tag in _split(line)}
    if name == "brand.md":
        found.add(HUMAN_FACING)
    return frozenset(found)


def parse_standards_line(brief: str) -> tuple[str, ...]:
    """Return the names on a brief's `Standards: <name>[, <name>...]` lines, lowercased, without repeats.

    Lines inside fenced code blocks are examples, not choices; `name.md` is the name `name`.
    """
    values = _LINE.findall(_strip_fences(brief))
    return tuple(dict.fromkeys(name for value in values for name in _split(value)))


def _is_top_level(name: str) -> bool:
    path = PurePosixPath(name)
    return path.suffix == ".md" and len(path.parts) == 1 and name != "README.md"


def narrow(files: dict[str, str], selected: dict[str, str], names: tuple[str, ...]) -> dict[str, str]:
    """Return `selected` without the tagged files `names` leaves out.

    A tagged file stays if one of its tags or its stem is named. Untagged files, language packs, configs
    and support files always stay: a brief cannot drop engineering or security. `base` names no file, so it
    leaves only those. `files` is everything captured, which the names are checked against: a name that is
    no tag, no stem and not `base` is a typo, and ValueError says so instead of dropping rules silently.
    """
    if not names:
        return selected
    known = {BASE}
    for name, text in files.items():
        if _is_top_level(name):
            known |= read_tags(name, text) | {PurePosixPath(name).stem}
    unknown = [n for n in names if n not in known]
    if unknown:
        raise ValueError(
            f"[standards] Standards: unknown name{'s' if len(unknown) > 1 else ''} "
            f"{', '.join(repr(n) for n in unknown)}; known: {', '.join(sorted(known))} "
            "(language packs are chosen automatically, not here)"
        )
    wanted = set(names)

    def keep(name: str, text: str) -> bool:
        if not _is_top_level(name):
            return True
        file_tags = read_tags(name, text)
        return not file_tags or bool((file_tags | {PurePosixPath(name).stem}) & wanted)

    return {name: text for name, text in selected.items() if keep(name, text)}
