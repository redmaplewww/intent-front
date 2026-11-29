"""Section outline indexing and query-focused excerpt extraction for large documents."""
from __future__ import annotations

import re


_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$", re.MULTILINE)
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9_#./-]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def split_sections(text: str) -> list[tuple[str, str]]:
    """Split markdown text into (heading, body) sections while preserving order."""
    if not text:
        return []
    matches = list(_HEADING_RE.finditer(text))
    if not matches:
        # Fall back to double-newline chunks so plain text is still searchable by block.
        chunks = [c.strip() for c in re.split(r"\n{2,}", text) if c.strip()]
        return [(f"段落 {i + 1}", c) for i, c in enumerate(chunks)]
    sections: list[tuple[str, str]] = []
    preamble = text[: matches[0].start()].strip()
    if preamble:
        sections.append(("概览", preamble))
    for i, m in enumerate(matches):
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        heading = m.group(2).strip()
        sections.append((heading, text[start:end].strip()))
    return sections


def doc_outline(doc) -> dict:
    """Compact metadata + section headings for context['documents']."""
    sections = split_sections(doc.text)
    headings = [h[:80] for h, _ in sections[:12]]
    return {
        "doc_id": doc.doc_id,
        "title": doc.title,
        "chars": len(doc.text),
        "sections": headings,
    }


def _query_terms(query: str) -> set[str]:
    terms: set[str] = set()
    for tok in _ASCII_TOKEN_RE.findall(query.lower()):
        terms.add(tok)
    for run in _CJK_RUN_RE.findall(query):
        # Extract 2-char and 3-char n-grams for robust Chinese domain keyword matching.
        n = len(run)
        for k in (2, 3):
            if n >= k:
                for i in range(n - k + 1):
                    terms.add(run[i : i + k])
    return terms


def _score_section(heading: str, body: str, terms: set[str]) -> int:
    if not terms:
        return 0
    h_low = heading.lower()
    b_low = body.lower()
    score = 0
    for term in terms:
        if term in h_low:
            score += 4
        elif term in b_low:
            score += 1
    return score


def extract_relevant_excerpt(doc, query: str, max_chars: int = 3600) -> str:
    """Return full text for small docs, or highest-relevance sections within max_chars."""
    text = doc.text or ""
    if len(text) <= max_chars:
        return text
    sections = split_sections(text)
    if not sections:
        return text[:max_chars]
    terms = _query_terms(query)
    scored = [
        (_score_section(h, b, terms), idx, h, b)
        for idx, (h, b) in enumerate(sections)
    ]
    selected_indices: set[int] = set()
    used = 0
    # Always preserve the opening intro/principles section if compact.
    intro_cap = min(650, max_chars // 4)
    if sections:
        selected_indices.add(0)
        used += min(len(sections[0][1]), intro_cap)

    for score, idx, _, body in sorted(scored, key=lambda x: (-x[0], x[1])):
        if idx in selected_indices:
            continue
        if score <= 0 and len(selected_indices) >= 2:
            break
        remaining = max_chars - used - 40
        if remaining < 180:
            break
        selected_indices.add(idx)
        used += min(len(body), remaining)

    parts: list[str] = []
    budget = max_chars - 40
    for idx in sorted(selected_indices):
        _, body = sections[idx]
        if idx == 0 and len(body) > intro_cap and len(selected_indices) > 1:
            chunk = body[:intro_cap].rstrip() + "…"
        else:
            chunk = body
        if len(chunk) > budget:
            chunk = chunk[: max(0, budget)].rstrip() + "…"
        if chunk:
            parts.append(chunk)
            budget -= len(chunk) + 2
        if budget <= 0:
            break
    joined = "\n\n".join(parts)
    return f"{joined}\n\n[按需节选：已匹配最相关章节，原文共 {len(text)} 字]"


def preselect_excerpts(docs: list, query: str, max_total_chars: int = 4200) -> list[dict]:
    """Proactively attach compact, query-relevant doc excerpts to avoid multi-round read loops."""
    if not docs:
        return []
    terms = _query_terms(query)
    ranked: list[tuple[int, int, object]] = []
    for idx, doc in enumerate(docs):
        if getattr(doc, "doc_id", "") == "rule-truncation":
            continue
        sections = split_sections(doc.text or "")
        best = max((_score_section(h, b, terms) for h, b in sections), default=0)
        # Prioritize explicitly matched docs and core rule files (AGENTS.md / README.md).
        is_rule = getattr(doc, "doc_id", "").startswith("rule-")
        priority = best * 10 + (5 if is_rule else 0)
        if priority > 0 or len(doc.text or "") <= 1200:
            ranked.append((priority, idx, doc))
    ranked.sort(key=lambda x: (-x[0], x[1]))

    result: list[dict] = []
    remaining = max_total_chars
    for _, _, doc in ranked[:3]:
        if remaining < 400:
            break
        per_doc = min(remaining, 2200)
        excerpt = extract_relevant_excerpt(doc, query, max_chars=per_doc)
        result.append({"doc_id": doc.doc_id, "title": doc.title, "excerpt": excerpt})
        remaining -= len(excerpt)
    return result
