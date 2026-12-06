"""Cutting a post text at the evidence spans the scoring assistant found."""


def valid_span(span, length):
    """(start, end) when the span is a non-empty range inside the text."""
    if not isinstance(span, dict):
        return None
    start, end = span.get('start'), span.get('end')
    for value in (start, end):
        if not isinstance(value, int) or isinstance(value, bool):
            return None
    if 0 <= start < end <= length:
        return start, end
    return None


def highlight_segments(text, evidence_by_criterion):
    """Cut `text` into [(segment_text, [criterion names])] in order.

    `evidence_by_criterion` is {name: [{'start': int, 'end': int}, ...]} with
    offsets counted in code points, so an emoji is one position, as in a
    Python str. A range may overlap another one, also from another
    criterion: the segment it shares then lists every criterion that covers
    it. A range that is not inside the text is ignored. A segment no range
    covers has an empty list, and neighbours with the same names are joined.
    """
    if not text:
        return []
    spans = []
    for name, evidence in (evidence_by_criterion or {}).items():
        for span in evidence or []:
            found = valid_span(span, len(text))
            if found:
                spans.append((name, *found))
    cuts = sorted({0, len(text), *(s[1] for s in spans),
                   *(s[2] for s in spans)})
    segments = []
    for start, end in zip(cuts, cuts[1:]):
        names = []
        for name, span_start, span_end in spans:
            if span_start <= start and end <= span_end \
                    and name not in names:
                names.append(name)
        if segments and segments[-1][1] == names:
            segments[-1] = (segments[-1][0] + text[start:end], names)
        else:
            segments.append((text[start:end], names))
    return segments
