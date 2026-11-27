"""Confirmed domain profiles and read-only extraction of draft profiles."""

import json
import os
from pathlib import Path
import re
import tempfile
import time

from .models import WorkScopeProfile


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        # Windows sync/index readers can briefly hold the destination without FILE_SHARE_DELETE.
        for attempt in range(5):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)


def checked_id(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("无效的标识")
    return value


class ScopeStore:
    def __init__(self, data_root):
        self.directory = Path(data_root) / "intent_front" / "scopes"

    def get(self, scope_id):
        path = self.directory / (checked_id(scope_id) + ".json")
        return WorkScopeProfile.model_validate_json(path.read_bytes())

    def all(self):
        return [self.get(path.stem) for path in sorted(self.directory.glob("*.json"))]

    def confirm_scope(self, profile):
        saved = profile.model_copy(update={"updated_at": time.time()})
        atomic_json(self.directory / (saved.scope_id + ".json"), saved.model_dump())
        return saved

    def apply_scope_patch(self, scope_id, patch):
        if {"scope_id", "updated_at"} & patch.keys():
            raise ValueError("提案不能修改档案标识或更新时间")
        candidate = WorkScopeProfile.model_validate(
            {**self.get(scope_id).model_dump(), **patch}
        )
        return self.confirm_scope(candidate)


def paragraphs(text, limit=8000):
    while len(text) > limit:
        boundary = text.rfind("\n", 0, limit) + 1 or limit
        yield text[:boundary]
        text = text[boundary:]
    if text:
        yield text


async def draft_scope_from_doc(llm, scope_id, doc_title, doc_text):
    from .lrv_loop import call_llm_with_retry

    checked_id(scope_id)
    context = {"scope_id": scope_id, "title": doc_title}
    if len(doc_text) > 16000:
        from .models import ScopeNotes

        parts = []
        for chunk in paragraphs(doc_text):
            notes = await call_llm_with_retry(
                llm, "scope_notes", {**context, "text": chunk}, ScopeNotes
            )
            parts.append(notes.summary)
        context["notes"] = parts
    else:
        context["text"] = doc_text
    draft = await call_llm_with_retry(llm, "scope_draft", context, WorkScopeProfile)
    return draft.model_copy(update={"scope_id": scope_id, "updated_at": 0.0})
