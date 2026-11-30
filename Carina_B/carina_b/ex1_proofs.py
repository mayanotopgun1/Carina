"""Edit Verus proof fragments at source-bound locations without replacing Rust."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any, Dict, List

from .inventory import SourceError, mask_source
from .proof_annotations import (_close, _function_body, _loop_body, _owned,
                                _site_index, _skip, strip_annotations, validate_annotations)

_LOOP_CLAUSE = re.compile(r'\b(?:invariant(?:_except_break|_ensures)?|decreases)\b')


def _blank(source: str, ranges: list) -> str:
    chars = list(source)
    for start, end in ranges:
        for position in range(start, end):
            if chars[position] not in '\r\n':
                chars[position] = ' '
    return ''.join(chars)


def _opaque(clean: str) -> list:
    ranges = []
    for match in re.finditer(r'\b(?:macro_rules\s*!\s*\w+|[A-Za-z_]\w*\s*!)\s*([({\[])', clean):
        if not re.match(r'verus\s*!', clean[match.start():]):
            ranges.append((match.start(), _close(clean, match.end() - 1) + 1))
    return ranges


def _inside(position: int, ranges: list) -> bool:
    return any(start <= position < end for start, end in ranges)


def _statement_end(clean: str, match: Any) -> int:
    position = _skip(clean, match.end())
    if match.group() == 'proof':
        if clean[position:position + 1] != '{':
            raise SourceError('EX1 cannot identify a proof block boundary')
        end = _close(clean, position) + 1
    else:
        if clean[position:position + 1] != '(':
            raise SourceError('EX1 cannot identify an assertion boundary')
        end = _close(clean, position) + 1
        position = _skip(clean, end)
        by = re.match(r'by\b', clean[position:])
        if by:
            position = _skip(clean, position + by.end())
            if clean[position:position + 1] == '(':
                position = _skip(clean, _close(clean, position) + 1)
            if clean[position:position + 1] == '{':
                end = _close(clean, position) + 1
            elif clean[position:position + 1] == ';':
                return position + 1
            else:
                raise SourceError('EX1 cannot identify an assert-by boundary')
        elif clean[position:position + 1] != ';':
            raise SourceError('EX1 cannot identify an assertion terminator')
        else:
            return position + 1
    following = _skip(clean, end)
    return following + 1 if clean[following:following + 1] == ';' else end


def _context(source: str, functions: List[str]):
    clean = mask_source(source)
    opaque = _opaque(clean)
    owned = _owned(source)
    owned_ranges = [(match.start(), match.end()) for match in owned]
    ranges = []

    def existing(identifier, name, kind, start, end, marked=False, text=None):
        fragment = source[start:end] if text is None else text
        ranges.append({'id': identifier, 'function': name, 'kind': kind,
                       'line': source.count('\n', 0, start) + 1,
                       'context': fragment.strip()[:240], '_start': start, '_end': end,
                       '_text': fragment.strip(), '_owned': marked})

    for name in functions:
        matches = [match for match in re.finditer(r'\bfn\s+' + re.escape(name) + r'\s*(?:<[^;{}]*>)?\s*\(', clean)
                   if not _inside(match.start(), opaque)]
        if len(matches) != 1:
            raise SourceError('EX1 requires one explicit source definition: ' + name)
        body, end = _function_body(clean, matches[0].start(), name)
        for match in owned:
            if body < match.start() < end:
                existing(match.group(1), name, match.group(2), match.start(), match.end(),
                         marked=True, text=match.group(3))

        proof_ranges = []
        position = body + 1
        proof_number = 0
        token = re.compile(r'\b(?:assert|proof)\b')
        while (match := token.search(clean, position, end)) is not None:
            position = match.end()
            if _inside(match.start(), opaque + owned_ranges):
                continue
            previous = clean[body + 1:match.start()].rstrip()
            if previous and previous[-1] not in '{;}':
                continue
            following = _skip(clean, match.end())
            if clean[following:following + 1] != ('{' if match.group() == 'proof' else '('):
                continue
            finish = _statement_end(clean, match)
            if finish > end:
                raise SourceError('EX1 proof extends beyond its function')
            position = finish
            # Keep system-generated output-trace instrumentation fixed so EX1
            # can never delete or alter recorded stdout semantics.
            if '_carina_output_trace' in clean[match.start():finish]:
                proof_ranges.append((match.start(), finish))
                continue
            # Keep an existing outer proof with nested owned fragments fixed;
            # its owned locations remain independently editable.
            if any(start < finish and match.start() < stop for start, stop in owned_ranges):
                continue
            proof_number += 1
            proof_ranges.append((match.start(), finish))
            existing(name + '.existingProof' + str(proof_number), name, 'proof', match.start(), finish)

        loop_clean = _blank(clean, proof_ranges + owned_ranges)
        invariant_number = 0
        for match in re.finditer(r'\b(for|while|loop)\b', loop_clean[body + 1:end]):
            start = body + 1 + match.start()
            if _inside(start, opaque):
                continue
            head = body + 1 + match.end()
            if match.group(1) == 'for' and loop_clean[_skip(loop_clean, head):].startswith('<'):
                continue
            loop_body, _loop_end = _loop_body(loop_clean, head, end, match.group(1))
            position = head
            first = None
            while position < loop_body:
                clause = _LOOP_CLAUSE.match(loop_clean, position)
                if clause is not None:
                    first = position
                    break
                if loop_clean[position] in '([{':
                    position = _close(loop_clean, position) + 1
                else:
                    position += 1
            if first is None:
                continue
            # Owned loop clauses can sit beside original handwritten clauses.
            # Register each unowned contiguous clause section independently.
            cursor = first
            for owned_start, owned_end in sorted(owned_ranges):
                if owned_start >= loop_body or owned_end <= cursor:
                    continue
                if cursor < owned_start and loop_clean[cursor:owned_start].strip():
                    invariant_number += 1
                    existing(name + '.existingInvariant' + str(invariant_number), name,
                             'invariant', cursor, owned_start)
                cursor = max(cursor, owned_end)
            cursor = _skip(loop_clean, cursor)
            if cursor < loop_body and loop_clean[cursor:loop_body].strip():
                invariant_number += 1
                existing(name + '.existingInvariant' + str(invariant_number), name,
                         'invariant', cursor, loop_body)

    occupied = sorted((site['_start'], site['_end']) for site in ranges)
    if any(left[1] > right[0] for left, right in zip(occupied, occupied[1:])):
        raise SourceError('EX1 proof locations overlap')
    skeleton = _blank(source, occupied)
    sites = list(ranges)
    identifiers = {site['id'] for site in sites}
    if len(identifiers) != len(sites):
        raise SourceError('EX1 proof location identifiers are duplicated')
    for site in _site_index(skeleton, functions):
        identifier = site['id']
        while identifier in identifiers:
            identifier += '.insert'
        identifiers.add(identifier)
        sites.append({**site, 'id': identifier, '_start': site['_offset'],
                      '_end': site['_offset'], '_text': None, '_owned': False})
    return sites, skeleton


def proof_context(source: str, functions: List[str]):
    """Expose insertion sites and existing proof text, never editable offsets."""
    sites, _skeleton = _context(source, functions)
    public = [{key: site[key] for key in ('id', 'function', 'kind', 'line', 'context')}
              for site in sites]
    annotations = [{'site': site['id'], 'kind': site['kind'], 'text': site['_text']}
                   for site in sites if site['_text'] is not None]
    return public, annotations


def restore_owned_proofs(original_source: str, new_plain_source: str) -> str:
    """Restore previous owned fragments at unchanged source anchors after a spec edit."""
    matches = _owned(original_source)
    if not matches:
        return new_plain_source
    original_plain = strip_annotations(original_source)
    equal = [item for item in SequenceMatcher(None, original_plain, new_plain_source,
                                              autojunk=False).get_opcodes() if item[0] == 'equal']
    removed, changes = 0, []
    for match in matches:
        offset = match.start() - removed
        candidates = {new_start + offset - start for _tag, start, end, new_start, _new_end in equal
                      if start <= offset <= end}
        if len(candidates) != 1:
            raise SourceError('EX1 cannot restore an existing proof at a changed source boundary')
        changes.append((candidates.pop(), match.group()))
        removed += match.end() - match.start()
    restored = new_plain_source
    for offset, fragment in sorted(changes, reverse=True):
        restored = restored[:offset] + fragment + restored[offset:]
    if strip_annotations(restored) != new_plain_source:
        raise SourceError('EX1 proof restoration changed the submitted source')
    return restored


def _projection(source: str, functions: List[str]):
    _sites, skeleton = _context(source, functions)
    return re.findall(r'\w+|[^\w\s]', mask_source(skeleton))


def apply_proof_updates(source: str, annotations: list, functions: List[str]) -> str:
    """Apply only validated proof replacements or additions at current sites."""
    sites, _skeleton = _context(source, functions)
    validate_annotations({'reason': 'Apply source-bound proof updates.',
                          'annotations': annotations}, sites)
    indexed = {site['id']: site for site in sites}
    changes = []
    for annotation in annotations:
        site, text = indexed[annotation['site']], annotation['text']
        if site['_text'] is not None and text.strip() == site['_text'].strip():
            continue
        if site['_text'] is None or site['_owned']:
            replacement = (('\n/* carina-ps3-begin:' + site['id'] + ':' + site['kind'] + ' */\n'
                            + text + '\n/* carina-ps3-end */\n') if text else '')
        else:
            trailing = re.search(r'\s*$', source[site['_start']:site['_end']]).group()
            replacement = text + trailing if text else ''
        changes.append((site['_start'], site['_end'], replacement))
    rewritten = source
    for start, end, replacement in sorted(changes, reverse=True):
        rewritten = rewritten[:start] + replacement + rewritten[end:]
    if _projection(rewritten, functions) != _projection(source, functions):
        raise SourceError('EX1 proof update changed executable source or specification')
    return rewritten
