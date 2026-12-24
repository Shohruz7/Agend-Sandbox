"""The `*** Begin Patch` format, turned into the unified diff `git apply` takes.

Models trained on it send it whatever the tool description says: in M8's round it was 102 of
487 `apply_patch` calls, and about 80 more were unified diffs ending in a stray
`*** End Patch`. Git still does the applying, so a patch is applied whole or not at all, and
git's own checks on paths and symlinks hold.

    *** Begin Patch
    *** Update File: a.py        (or `Add File`, `Delete File`)
    *** Move to: b.py            (optional, updates only)
    @@ def f():                  (optional: look below this line)
     context
    -old
    +new
    *** End Patch

A change has no line numbers, so it is placed by its context. Text that fits in several
places is refused rather than guessed at.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

BEGIN, END, EOF = "*** Begin Patch", "*** End Patch", "*** End of File"
_OP = re.compile(r"\*\*\* (Add|Update|Delete) File: (.+)")
_MOVE = re.compile(r"\*\*\* Move to: (.+)")
# `@@ -1,3 +1,4 @@ def f():`: the numbers are often wrong, the text after them is a hint.
_NUMBERED = re.compile(r"@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
_UNSAFE = re.compile(r'[\x00-\x1f\x7f"\\]')  # git would need these quoted


class PatchFormatError(ValueError):
    """The patch can't be read or placed; the message is for the model."""


@dataclass
class _Hunk:
    below: str = ""  # look below this line
    lines: list[str] = field(default_factory=list)  # each starts with ' ', '-' or '+'
    at_end: bool = False


@dataclass
class _File:
    kind: str  # Add, Update or Delete
    path: str
    move_to: str | None = None
    added: list[str] = field(default_factory=list)
    # One list per `Update File` section: each section is searched from the top.
    sections: list[list[_Hunk]] = field(default_factory=list)


async def to_unified(
    patch: str, resolve: Callable[[str], str], read: Callable[[str], Awaitable[bytes]]
) -> str:
    """`patch` as a unified diff. One that already is comes back as it was, without stray
    begin and end lines. `resolve` checks a path and makes it relative to the workspace."""
    lines = patch.strip("\r\n").split("\n")
    marked = lines[0].strip() == BEGIN
    body = lines[1:] if marked else lines
    if _OP.match(next((x for x in body if x.strip()), "")) is None:
        ended = body[-1:] and body[-1].strip() == END
        return "\n".join(body[:-1] if ended else body) + "\n" if marked or ended else patch
    out = []
    for f in _parse([x.removesuffix("\r") for x in body], resolve):
        old = b"" if f.kind == "Add" else await read(f.path)
        out.append(_diff(f, old))
    return "".join(out)


def _parse(lines: Sequence[str], resolve: Callable[[str], str]) -> list[_File]:
    def checked(raw: str) -> str:
        path = resolve(raw)
        if path == "." or _UNSAFE.search(path):
            raise PatchFormatError(f"{raw!r} is not a usable file name")
        return path

    files: dict[str, _File] = {}
    f: _File | None = None
    for n, line in enumerate(lines, 1):
        if line.strip() == END:
            if any(x.strip() for x in lines[n:]):
                raise PatchFormatError(f"there is text after {END!r}; send one patch per call")
            break
        if op := _OP.match(line):
            path = checked(op[2])
            f = files.get(path)
            if f is not None and not (f.kind == op[1] == "Update"):
                raise PatchFormatError(f"{path} is in the patch twice")
            f = files.setdefault(path, _File(op[1], path))
            f.sections.append([])
        elif f is None:
            if line.strip():
                raise PatchFormatError(f"unexpected line before the first file: {line!r}")
        elif f.kind == "Add":
            if line.startswith("+"):
                f.added.append(line[1:])
            elif line.strip():
                raise PatchFormatError(f"{f.path}: every line of a new file starts with '+'")
            elif any(x.startswith("+") for x in _rest_of_file(lines[n:])):
                raise PatchFormatError(f"{f.path}: write an empty line of a new file as '+'")
        elif f.kind == "Delete":
            if line.strip():
                raise PatchFormatError(f"{f.path}: a deleted file takes no lines")
        else:
            _update_line(f, line, checked)
    if not files:
        raise PatchFormatError("the patch names no file")
    return list(files.values())


def _rest_of_file(lines: Sequence[str]) -> Sequence[str]:
    end = next((i for i, x in enumerate(lines) if x.startswith("*** ")), len(lines))
    return lines[:end]


def _update_line(f: _File, line: str, checked: Callable[[str], str]) -> None:
    hunks = f.sections[-1]
    if (move := _MOVE.match(line)) and not hunks:
        f.move_to = checked(move[1])
    elif line.startswith("@@"):
        rest = _NUMBERED.sub("", line, count=1) if _NUMBERED.match(line) else line[2:]
        hunks.append(_Hunk(below=rest.strip()))
    elif line.strip() == EOF and hunks:
        hunks[-1].at_end = True
    elif line[:1] in ("", " ", "-", "+"):
        if not hunks:
            hunks.append(_Hunk())
        hunks[-1].lines.append(line or " ")
    else:
        raise PatchFormatError(
            f"{f.path}: a line must start with ' ', '-', '+' or '@@', not {line[:60]!r}"
        )


def _diff(f: _File, data: bytes) -> str:
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise PatchFormatError(f"{f.path} is not a UTF-8 text file") from None
    old = text.split("\n")
    ends = old[-1] == ""  # the last line has its newline
    if ends:
        old.pop()
    new = f.added if f.kind == "Add" else []
    if f.kind == "Update":
        new = old
        for hunks in f.sections:
            new = _update(f.path, new, hunks)
        if new == old and f.move_to is None:
            raise PatchFormatError(f"{f.path}: the patch changes nothing")
    to = f.move_to or f.path
    head = f"diff --git a/{f.path} b/{to}\n"
    if f.kind != "Update":
        head += f"{'new' if f.kind == 'Add' else 'deleted'} file mode 100644\n"
    elif to != f.path:
        head += f"rename from {f.path}\nrename to {to}\n"
    body = list(difflib.unified_diff(_keep(old, ends), _keep(new, ends), n=3))[2:]
    if not body:
        return head
    # The tab ends a name that holds spaces.
    a = "/dev/null" if f.kind == "Add" else f"a/{f.path}\t"
    b = "/dev/null" if f.kind == "Delete" else f"b/{to}\t"
    marked = (x if x.endswith("\n") else f"{x}\n\\ No newline at end of file\n" for x in body)
    return f"{head}--- {a}\n+++ {b}\n{''.join(marked)}"


def _keep(lines: Sequence[str], ends: bool) -> list[str]:
    out = [f"{x}\n" for x in lines]
    if out and not ends:
        out[-1] = out[-1][:-1]
    return out


def _update(path: str, lines: list[str], hunks: Sequence[_Hunk]) -> list[str]:
    crlf = bool(lines) and all(x.endswith("\r") for x in lines[:-1] or lines)
    out: list[str] = []
    at = 0  # everything before this line is settled
    for h in hunks:
        # A blank line before the next marker is layout, not context.
        body = list(h.lines)
        while body and body[-1] == " ":
            body.pop()
        start = at
        if h.below:
            start = _below(path, lines, h.below, at)
        want = [x[1:] for x in body if x[0] != "+"]
        if body:
            pos = _find(path, lines, want, start, h)
            out += lines[at:pos]
            for x in body:
                if x[0] == "+":
                    out.append(x[1:] + "\r" if crlf else x[1:])
                    continue
                if x[0] == " ":
                    out.append(lines[pos])  # the file's own line, trailing spaces included
                pos += 1
            at = pos
        else:  # only a place to look below: the next hunk starts there
            out += lines[at:start]
            at = start
    return out + lines[at:]


def _below(path: str, lines: Sequence[str], text: str, at: int) -> int:
    for i in range(at, len(lines)):
        if lines[i].strip() == text:
            return i + 1
    raise PatchFormatError(f"{path}: no line {text!r} to look below; copy it from the file")


def _find(path: str, lines: Sequence[str], want: Sequence[str], start: int, h: _Hunk) -> int:
    if not want:
        if h.at_end or not lines:
            return len(lines)
        if h.below:
            return start
        raise PatchFormatError(f"{path}: added lines need some unchanged lines around them")
    last = len(lines) - len(want)
    places = range(max(start, last) if h.at_end else start, last + 1)
    n = len(want)
    found = [i for i in places if list(lines[i : i + n]) == list(want)]
    if not found:  # models often lose spaces at the end of a line
        bare = [x.rstrip() for x in want]
        found = [i for i in places if [x.rstrip() for x in lines[i : i + n]] == bare]
    if not found:
        shown = "\n".join(want[:5])
        raise PatchFormatError(f"{path}: these lines are not in the file as given:\n{shown}")
    if len(found) > 1 and not h.below:
        where = ", ".join(str(i + 1) for i in found[:5])
        raise PatchFormatError(
            f"{path}: the lines to change are in several places (lines {where}). "
            "Add more unchanged lines around them, or `@@` and the line they are below"
        )
    return found[0]
