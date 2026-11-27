"""Apply a complete patch to a copy, preserving stable item IDs and provenance."""

from uuid import uuid4
import re
import unicodedata

from .models import ConfirmedItem, RejectedItem


def new_id():
    return uuid4().hex


def normalized(text):
    text = "".join(unicodedata.normalize("NFKC", text).casefold().split())
    # Compare an option with the same option phrased as a tentative action.
    return re.sub(r"^(?:(?:暂定|暂时|考虑|计划|建议|采用|使用|加入|添加))+", "", text)


def apply_patch(ledger, patch, msg_id):
    result = ledger.model_copy(deep=True)
    if patch.goal is not None:
        result.goal = patch.goal
    for old_id, new_text in patch.replace_confirmed.items():
        index = next(
            (i for i, item in enumerate(result.confirmed) if item.id == old_id), None
        )
        if index is None:
            raise ValueError("待替换的已确认项不存在")
        result.confirmed[index] = ConfirmedItem(
            id=old_id, text=new_text, source_msg_id=msg_id
        )
    rules = {r.id: r for r in [*result.domain_rules, *patch.add_domain_rules]}
    result.domain_rules = list(rules.values())
    known = {normalized(c.text) for c in result.confirmed}
    known.update(normalized(r.rule) for r in result.domain_rules)
    for text in patch.add_confirmed:
        key = normalized(text)
        if key not in known:
            known.add(key)
            result.confirmed.append(
                ConfirmedItem(id=new_id(), text=text, source_msg_id=msg_id)
            )
    for rejected in patch.add_rejected:
        item = RejectedItem(id=new_id(), source_msg_id=msg_id, **rejected)
        if normalized(item.belief) not in {
            normalized(r.belief) for r in result.rejected
        }:
            result.rejected.append(item)
    # The model identifies semantic equivalents by ID. Also remove direct text matches.
    rejected_text = {normalized(r.belief) for r in result.rejected}
    assumptions = {a.id: a for a in [*result.assumptions, *patch.add_assumptions]}
    result.assumptions = [
        a
        for a in assumptions.values()
        if a.id not in patch.remove_assumption_ids
        and normalized(a.text) not in rejected_text
    ]
    result.open_gaps = list(patch.open_gaps)
    return result
