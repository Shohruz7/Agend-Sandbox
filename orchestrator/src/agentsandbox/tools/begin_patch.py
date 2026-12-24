"""The `*** Begin Patch` format, turned into the unified diff `git apply` takes.

Models trained on it send it whatever the tool description says: in M8's round it was 102 of
487 `apply_patch` calls, and about 80 more were unified diffs ending in a stray
`*** End Patch`. Git still does the applying, so a patch is applied whole or not at all, and
git's own checks on paths and symlinks hold.

    *** Begin Patch
    *** Update File: a.py        (or `Add File`, `Delete File`)
    *** Move to: b.py            (optional, updates only)
    @@ def f():                  (optional: which of several places)
     context
    -old
    +new
    *** End Patch

A change has no line numbers, so it is placed by its context. Text that fits in several
places is refused rather than guessed at.
"""

from __future__ import annotations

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
    below: str = ""  # the text after `@@`: a line the change is below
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
        ended = body[-1:] and body[-1].rstrip() == END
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
        if line.rstrip() == END:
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
    # Git takes two files written to one place, and the first is lost.
    written: set[str] = set()
    for f in files.values():
        to = f.move_to or f.path
        if f.kind != "Delete" and to in written:
            raise PatchFormatError(f"two files in the patch end up as {to}")
        written.add(to)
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
    elif line.rstrip() == EOF and hunks:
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
    eol = "\r\n" if 0 < text.count("\n") == text.count("\r\n") else "\n"
    old = text.split(eol)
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
    body = _hunk(_keep(old, eol, ends), _keep(new, eol, ends))
    if not body:
        return head
    # The tab ends a name that holds spaces.
    a = "/dev/null" if f.kind == "Add" else f"a/{f.path}\t"
    b = "/dev/null" if f.kind == "Delete" else f"b/{to}\t"
    return f"{head}--- {a}\n+++ {b}\n{body}"


def _keep(lines: Sequence[str], eol: str, ends: bool) -> list[str]:
    out = [x + eol for x in lines]
    if out and not ends:
        out[-1] = lines[-1]
    return out


def _hunk(old: Sequence[str], new: Sequence[str]) -> str:
    """Everything from the first changed line to the last as one hunk: linear in the file's
    size, where `difflib` can take minutes."""
    if old == new:
        return ""
    short = min(len(old), len(new))
    top = next((i for i in range(short) if old[i] != new[i]), short)
    tail = next((i for i in range(short - top) if old[-1 - i] != new[-1 - i]), short - top)
    lo, after = max(top - 3, 0), min(tail, 3)
    gone, added = old[top : len(old) - tail], new[top : len(new) - tail]
    lines = [f" {x}" for x in old[lo:top]] + [f"-{x}" for x in gone] + [f"+{x}" for x in added]
    lines += [f" {x}" for x in old[len(old) - tail :][:after]]
    kept = top - lo + after
    a, b = kept + len(gone), kept + len(added)
    out = f"@@ -{lo + 1 if a else 0},{a} +{lo + 1 if b else 0},{b} @@\n"
    return out + "".join(
        x if x.endswith("\n") else f"{x}\n\\ No newline at end of file\n" for x in lines
    )


def _update(path: str, lines: Sequence[str], hunks: Sequence[_Hunk]) -> list[str]:
    out: list[str] = []
    at = 0  # everything before this line is settled
    scope = range(len(lines))  # `@@ class A:` alone narrows the next change to that class
    for h in hunks:
        body = list(h.lines)
        # A blank line before the next marker is layout, not context.
        while body and body[-1] == " " and not h.at_end:
            body.pop()
        heads = [i for i in scope if lines[i].strip() == h.below] if h.below else []
        if not body:
            if h.below:
                head = _only(path, heads, h.below)
                scope = range(head + 1, _block_end(lines, head))
            continue
        want = [x[1:] for x in body if x[0] != "+"]
        if want:
            pos = _find(path, lines, want, range(max(at, scope.start), scope.stop), heads, h)
        elif h.at_end or not lines:
            pos = len(lines)
        elif h.below:
            pos = _only(path, heads, h.below) + 1
        else:
            raise PatchFormatError(f"{path}: added lines need some unchanged lines around them")
        if pos < at:
            raise PatchFormatError(f"{path}: put the changes in the order they are in the file")
        out += lines[at:pos]
        for x in body:
            if x[0] == "+":
                out.append(x[1:])
                continue
            if x[0] == " ":
                out.append(lines[pos])  # the file's own line, trailing spaces included
            pos += 1
        at = pos
        scope = range(len(lines))
    return out + list(lines[at:])


def _only(path: str, heads: Sequence[int], text: str) -> int:
    if not heads:
        raise PatchFormatError(f"{path}: no line {text!r}; copy it from the file")
    if len(heads) > 1:
        raise _several(path, heads, f"the line {text!r} is")
    return heads[0]


def _several(path: str, places: Sequence[int], what: str) -> PatchFormatError:
    where = ", ".join(str(i + 1) for i in places[:5])
    return PatchFormatError(
        f"{path}: {what} in several places (lines {where}). Add more unchanged lines around "
        "the change, or `@@` and the unique line it is below"
    )


def _block_end(lines: Sequence[str], head: int) -> int:
    """Where the block `lines[head]` opens stops, by indentation; the end of the file if it
    opens none."""

    def depth(x: str) -> int:
        return len(x) - len(x.lstrip())

    opened = False
    for i in range(head + 1, len(lines)):
        if not lines[i].strip():
            continue
        if depth(lines[i]) > depth(lines[head]):
            opened = True
        # A bracket back at this depth closes the header itself: `) -> int:`.
        elif lines[i].lstrip()[0] not in ")]}":
            return i if opened else len(lines)
    return len(lines)


def _find(
    path: str,
    lines: Sequence[str],
    want: Sequence[str],
    within: range,
    heads: Sequence[int],
    h: _Hunk,
) -> int:
    n = len(want)
    last = len(lines) - n
    places = range(max(within.start, last if h.at_end else 0), min(within.stop, last + 1))
    found = [i for i in places if lines[i] == want[0] and list(lines[i : i + n]) == want]
    if not found:  # models often lose spaces at the end of a line
        bare = [x.rstrip() for x in want]
        found = [
            i
            for i in places
            if lines[i].rstrip() == bare[0] and [x.rstrip() for x in lines[i : i + n]] == bare
        ]
    if not found:
        shown = "\n".join(want[:5])
        raise PatchFormatError(f"{path}: these lines are not in the file as given:\n{shown}")
    if len(found) > 1 and heads:  # the header decides, if one of them is in its block
        blocks = [range(i, _block_end(lines, i)) for i in heads]
        found = [i for i in found if any(i in b for b in blocks)] or found
    if len(found) > 1:
        raise _several(path, found, "the lines to change are")
    return found[0]
