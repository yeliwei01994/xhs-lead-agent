from __future__ import annotations

from .models import NoteItem, OCRBlock


def prefilter_note(note: NoteItem, include_keywords: list[str],
                   exclude_keywords: list[str]) -> tuple[bool, list[str], str]:
    main = [note.title, note.body]
    comments = [c.content for c in note.comments]
    def matches(parts, words):
        return [w for w in words if w and any(w.casefold() in p.casefold() for p in parts)]
    hits = matches(comments + main, include_keywords)
    sample = next((p for p in comments if matches([p], hits)), "")
    if not hits or (not sample and matches(main, exclude_keywords)):
        return False, [], ""
    return True, hits, sample or next(p for p in main if matches([p], hits))


def detect_risk_popup(texts_or_blocks, risk_keywords: list[str]) -> str | None:
    parts = [texts_or_blocks] if isinstance(texts_or_blocks, str) else texts_or_blocks
    text = "".join(p.text if isinstance(p, OCRBlock) else p for p in parts)
    compact = "".join(text.split()).casefold()
    return next((k for k in risk_keywords if k and "".join(k.split()).casefold() in compact), None)
