"""Merge generated verification changes while retaining unrelated local edits."""
from __future__ import annotations

from collections import Counter
from difflib import SequenceMatcher


class RepairConflict(ValueError):
    """A proposed repair overlaps a different local source modification."""


def _line_parts(line):
    if line.endswith('\r\n'):
        return line[:-2], '\r\n'
    if line.endswith(('\n', '\r')):
        return line[:-1], line[-1:]
    return line, ''


def _keys(lines):
    # LF and CRLF are equivalent; a missing final newline remains significant.
    return [(text, bool(ending)) for text, ending in map(_line_parts, lines)]


def _changes(before, after):
    return [(i, end, j, target_end)
            for tag, i, end, j, target_end in
            SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
            if tag != 'equal']


def _overlap(start, end, other_start, other_end):
    if start == end:
        return other_start <= start <= other_end
    if other_start == other_end:
        return start <= other_start <= end
    return max(start, other_start) < min(end, other_end)


def merge_verification_source(base: str, current: str, repaired: str) -> str:
    """Apply only nonconflicting base-to-repaired changes to current source.

    Different edits at the same insertion boundary are treated conservatively
    as conflicts. No source is returned until all proposed changes are checked.
    """
    base_lines = base.splitlines(keepends=True)
    current_lines = current.splitlines(keepends=True)
    repaired_lines = repaired.splitlines(keepends=True)
    baseline, edited, proposed = map(_keys, (base_lines, current_lines, repaired_lines))
    local_changes = _changes(baseline, edited)
    repair_changes = _changes(baseline, proposed)
    endings = [ending for _, ending in map(_line_parts, current_lines) if ending]
    newline = Counter(endings).most_common(1)[0][0] if endings else '\n'

    def position(offset):
        return offset + sum((target_end - target_start) - (end - start)
                            for start, end, target_start, target_end in local_changes
                            if end <= offset)

    changes = []
    for start, end, target_start, target_end in repair_changes:
        already_applied = False
        for local_start, local_end, local_target, local_target_end in local_changes:
            if (start == local_start and end == local_end
                    and proposed[target_start:target_end] == edited[local_target:local_target_end]):
                already_applied = True
            elif _overlap(start, end, local_start, local_end):
                raise RepairConflict('repair conflicts with local edits at base lines '
                                     + str(start + 1) + '-' + str(max(start + 1, end)))
        if already_applied:
            continue
        current_start, current_end = position(start), position(end)
        if edited[current_start:current_end] != baseline[start:end]:
            raise RepairConflict('cannot locate unchanged base lines '
                                 + str(start + 1) + '-' + str(max(start + 1, end)))
        replacement = [text + (newline if ending else '')
                       for text, ending in map(_line_parts, repaired_lines[target_start:target_end])]
        changes.append((current_start, current_end, replacement))
    for start, end, replacement in sorted(changes, reverse=True):
        current_lines[start:end] = replacement
    return ''.join(current_lines)
