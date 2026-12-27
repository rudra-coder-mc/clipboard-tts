"""Sentence-aware text chunking for responsive streaming synthesis and skipping."""

import re

_ABBREV_RE = re.compile(
    r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|Fig|No|Vol|Dept|Inc|Ltd|Co)|(?:\b[A-Z]))\.$",
    re.IGNORECASE,
)


def split_long_segment(seg: str, max_chars: int) -> list[str]:
    """Break a single overly long sentence on clause boundaries, then words."""
    if len(seg) <= max_chars:
        return [seg]
    pieces: list[str] = []
    clauses = re.split(r"(?<=[,;:])\s+", seg)
    buf = ""
    for clause in clauses:
        clause = clause.strip()
        if not clause:
            continue
        if len(clause) > max_chars:
            if buf:
                pieces.append(buf)
                buf = ""
            word_buf = ""
            for word in clause.split():
                candidate = f"{word_buf} {word}".strip() if word_buf else word
                if len(candidate) > max_chars and word_buf:
                    pieces.append(word_buf)
                    word_buf = word
                else:
                    word_buf = candidate
            if word_buf:
                buf = word_buf
        elif not buf:
            buf = clause
        elif len(buf) + 1 + len(clause) <= max_chars:
            buf = f"{buf} {clause}"
        else:
            pieces.append(buf)
            buf = clause
    if buf:
        pieces.append(buf)
    return pieces


def split_text_chunks(text: str, max_chars: int = 320) -> list[str]:
    """Split text into individual sentences for low-latency playback and skipping."""
    text = re.sub(r"\r\n?", "\n", text or "").strip()
    if not text:
        return []

    sentences: list[str] = []
    for para in re.split(r"\n+", text):
        para = para.strip()
        if not para:
            continue
        raw_parts = re.split(r"(?<=[.!?])(?:[\"')\]]*)\s+", para)
        pending = ""
        for part in raw_parts:
            part = part.strip()
            if not part:
                continue
            combined = f"{pending} {part}".strip() if pending else part
            # Keep abbreviations and bare list markers attached to the following sentence.
            if _ABBREV_RE.search(part) or re.fullmatch(r"\d+[.)]", part):
                pending = combined
                continue
            pending = ""
            sentences.extend(split_long_segment(combined, max_chars))
        if pending:
            sentences.extend(split_long_segment(pending, max_chars))

    return sentences
