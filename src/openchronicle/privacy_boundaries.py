"""Exact local identity boundaries and model review of ambiguous remainders.

No word lists: ordinary language is not inferred from a fixed suffix table.
"""
from __future__ import annotations


def merge_ranges(ranges):
    merged = []
    for start, end in sorted(set(ranges)):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def narrow_coarse_people(spans, anchors):
    """Replace an oversized historical name guess with exact known identities.

    Caller MUST inspect all remaining text with the model before returning it.
    Independent unknown people and every non-person category stay protected.
    """
    result = []
    for start, end, kind in spans:
        contained = [(a, b) for a, b in anchors if start <= a and b <= end]
        if kind == "private_person" and contained:
            result.extend((a, b, kind) for a, b in contained)
        else:
            result.append((start, end, kind))
    return result


def outside_anchors(start, end, anchors):
    position = start
    for left, right in anchors:
        if right <= position:
            continue
        if left >= end:
            break
        if position < left:
            yield position, min(left, end)
        position = max(position, right)
        if position >= end:
            return
    if position < end:
        yield position, end


def review_crossing_people(model_text, spans, anchors, inspect, *, max_reviews=16, context=128):
    """Reinspect model name spans that cross already-hidden identity boundaries.

    A fresh, independent model detection outside an anchor is never discarded.
    For ambiguous crossing spans, only successful review can release remainder
    text. Review failure propagates; excess review work keeps the remainder
    masked rather than releasing it. Context windows cannot cross an anchor.
    """
    result, cache = [], {}
    for start, end, kind in spans:
        if kind != "private_person" or not any(a < end and start < b for a, b in anchors):
            result.append((start, end, kind))
            continue
        for a, b in outside_anchors(start, end, anchors):
            if not model_text[a:b].strip():
                continue  # Only whitespace or already-masked local evidence.
            left = max([max(0, a-context), *[y for _, y in anchors if y <= a]])
            right = min([min(len(model_text), b+context), *[x for x, _ in anchors if x >= b]])
            while left < right and model_text[left].isspace():
                left += 1
            while left < right and model_text[right-1].isspace():
                right -= 1
            key = (left, right)
            if key not in cache:
                if len(cache) >= max_reviews:
                    result.append((a, b, kind))
                    continue
                cache[key] = inspect(model_text[left:right])
            for x, y, label in cache[key]:
                x, y = left+x, left+y
                if x < b and a < y:
                    # Keep the full independently detected entity, even when
                    # the first pass's remainder only covered part of it.
                    result.append((x, y, label))
    return result
