"""Merge the content of a contact's copies, field by field."""

from dataclasses import dataclass, field as dc_field
from typing import Optional

from .fields import SINGLETONS, SYNC_FIELDS, field_key, item_key, same_identity


@dataclass
class Version:
    """One account's copy of a contact."""
    content: dict
    base: Optional[dict]    # Content after the last sync or None if unknown
    updated: tuple          # Sortable modification time


@dataclass
class Merged:
    content: dict = dc_field(default_factory=dict)
    # Fields that must be written to all accounts in which they differ
    changed: set = dc_field(default_factory=set)
    # Fields that were given different values in several accounts
    conflicts: set = dc_field(default_factory=set)


def changed_fields(content, base):
    """Fields changed since the last sync."""
    return {f for f in SYNC_FIELDS if field_key(content, f) != field_key(base, f)}


def merge(versions):
    """Merge changes made since the last sync.

    Versions without a base are new to an established contact. They can add
    data but can't change or remove it. If none has a base, nothing says which
    is right and everything is kept.
    """
    newest_first = sorted(versions, key=lambda v: v.updated, reverse=True)
    known = [v for v in newest_first if v.base is not None]
    if not known:
        return _merge_unknown(newest_first)

    changes = [(v, changed_fields(v.content, v.base)) for v in known]
    merged = Merged()
    for field in SYNC_FIELDS:
        editors = [v for v, changed in changes if field in changed]
        items = (editors or known)[0].content.get(field, [])
        if editors:
            merged.changed.add(field)
            if any(field_key(v.content, field) != field_key(editors[0].content, field)
                   for v in editors):
                merged.conflicts.add(field)
                if field not in SINGLETONS:
                    items = _merge_lists(field, editors)
        for v in newest_first:
            if v.base is None and not (items and field in SINGLETONS):
                more = _add_items(field, items, v.content.get(field, []))
                if len(more) > len(items):
                    merged.changed.add(field)
                items = more
        if items:
            merged.content[field] = items
    return merged


def _merge_unknown(newest_first):
    """Merge with no history. Keep all items of lists, all notes and the newest
    of other singletons."""
    merged = Merged()
    for field in SYNC_FIELDS:
        present = [v for v in newest_first if v.content.get(field)]
        if not present:
            continue
        # Copies often differ in which item is primary. That alone is not
        # worth an update.
        if any(field_key(v.content, field, primary=False) !=
               field_key(newest_first[0].content, field, primary=False)
               for v in newest_first):
            merged.changed.add(field)
        items = present[0].content[field]
        if field == 'biographies':
            items = _join_notes([v.content[field][0] for v in present])
        elif field not in SINGLETONS:
            for v in present[1:]:
                items = _add_items(field, items, v.content[field])
        merged.content[field] = items
    return merged


def _join_notes(notes):
    """Combine notes into one, newest first. Omit any whose lines are all in
    another, so that joining again after an interruption changes nothing."""
    kept = []
    for note in notes:
        if any(_has_lines(k, note) for k in kept):
            continue
        kept = [k for k in kept if not _has_lines(note, k)] + [note]
    if len(kept) == 1:
        return kept
    joined = {'value': '\n\n'.join(n.get('value', '').strip() for n in kept)}
    types = {n.get('contentType', 'TEXT_PLAIN') for n in kept}
    joined['contentType'] = types.pop() if len(types) == 1 else 'TEXT_PLAIN'
    return [joined]


def _has_lines(note, other):
    """Does a note contain all of another, as consecutive whole lines?"""
    a, b = ('\n' + '\n'.join(n.get('value', '').strip().splitlines()) + '\n'
            for n in (note, other))
    return b in a


def _merge_lists(field, editors):
    """Combine additions and removals by several editors, newest first."""
    items = editors[0].content.get(field, [])
    for v in editors[1:]:
        old = {item_key(i) for i in v.base.get(field, [])}
        new = {item_key(i) for i in v.content.get(field, [])}
        items = [i for i in items if item_key(i) not in old - new]
        items = _add_items(field, items, [i for i in v.content.get(field, [])
                                          if item_key(i) not in old])
    # The API requires that a contact be in some group
    if field == 'memberships' and not items:
        items = next((v.content[field] for v in editors if v.content.get(field)), [])
    return items


def _add_items(field, items, more):
    """Append items not already present, keeping at most one primary."""
    items = list(items)
    for item in more:
        if any(same_identity(field, item, i) for i in items):
            continue
        if isinstance(item, dict) and any('metadata' in i for i in items):
            item = {k: v for k, v in item.items() if k != 'metadata'}
        items.append(item)
    return items
