"""Project identity and explicitly allowlisted rule documents."""
import hashlib
import json
import os
import time
from pathlib import Path

from .models import Document
from .scope import atomic_json


class RuleFiles(dict):
    """Preserve the filename -> text API while reporting the byte budget."""

    def __init__(self):
        super().__init__()
        self.truncation = {"truncated": False, "omitted_files": [], "omitted_bytes": 0}


def scan_rule_files(root: Path):
    root = root.resolve(strict=True)
    candidates = [root / name for name in ("AGENTS.md", "CLAUDE.md", "README.md", ".cursorrules")]
    for folder in (root / ".agents", root / ".agents" / "rules"):
        if folder.resolve().is_relative_to(root) and folder.is_dir():
            candidates.extend(sorted(folder.glob("*.md")))
    remaining = 64 * 1024
    result = RuleFiles()
    for path in candidates:
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file() or path.is_symlink():
            continue
        name = path.relative_to(root).as_posix()
        with resolved.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            data = handle.read(remaining)
        if remaining:
            result[name] = data.decode("utf-8-sig", errors="replace")
        remaining -= len(data)
        if size > len(data):
            result.truncation["truncated"] = True
            result.truncation["omitted_files"].append(name)
            result.truncation["omitted_bytes"] += size - len(data)
    return result


def refresh_rules(service, session, rules):
    # Stable IDs distinguish auto-mounted rules from manual attachments of the same name.
    kept = [d for d in session.docs if not d.doc_id.startswith("rule-")]
    for name, text in rules.items():
        identifier = hashlib.sha256(name.encode()).hexdigest()[:24]
        kept.append(Document(doc_id="rule-" + identifier, title=name, text=text))
    warning = getattr(rules, "truncation", {})
    if warning.get("truncated"):
        names = "、".join(warning["omitted_files"])
        kept.append(Document(doc_id="rule-truncation", title="规则读取不完整",
                             text=f"规则文件超出 64 KiB 读取上限，{names} 共省略 {warning['omitted_bytes']} 字节。"))
    if kept != session.docs:
        session.docs = kept
        service.event(session, "workspace.rules", rule_files=list(rules), **warning)


class Workspaces:
    def __init__(self, root):
        self.path = root / "workspaces.json"

    def all(self):
        return json.loads(self.path.read_text("utf8")) if self.path.exists() else []

    def bind(self, service, path, new_session=False):
        if not path.strip():
            raise ValueError("请选择项目目录")
        root = Path(path).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError("项目路径必须是目录")
        rules = scan_rule_files(root)
        key = hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()
        entries = self.all()
        previous = next((w for w in entries if w["workspace_id"] == key), None)
        session = None
        if previous and not new_session:
            try:
                session = service.session(previous["last_session_id"])
            except FileNotFoundError:
                pass
        restored = session is not None
        session = session or service.create(title=root.name)
        refresh_rules(service, session, rules)
        record = dict(workspace_id=key, path=str(root), name=root.name or root.anchor,
                      last_session_id=session.session_id, rule_files=list(rules), **rules.truncation, updated_at=time.time())
        atomic_json(self.path, [record, *(w for w in entries if w["workspace_id"] != key)])
        return dict(workspace=record, session_id=session.session_id, restored=restored, rule_files=list(rules), **rules.truncation)


def export_brief(s):
    if s.briefs:
        b = s.briefs[-1]
        version, source = b.intent_version, "brief"
        sections = [("执行模式", b.mode), ("目标", b.goal), ("必须保留", b.must_keep),
                    ("严禁事项", b.do_not), ("暂定假设", b.assumptions),
                    ("变更说明", b.delta_from_prev), ("验收条件", b.done_when)]
    elif getattr(s, "pending_dispatch", None):
        b = s.pending_dispatch.brief
        version, source = b.intent_version, "pending_brief"
        sections = [("执行模式", b.mode), ("目标", b.goal), ("必须保留", b.must_keep),
                    ("严禁事项", b.do_not), ("暂定假设", b.assumptions),
                    ("变更说明", b.delta_from_prev), ("验收条件", b.done_when)]
    else:
        ledger = s.ledger
        version, source = s.intent_version, "ledger"
        sections = [("目标", ledger.goal), ("已确认约束", [c.text for c in ledger.confirmed]),
                    ("业务硬前提", [r.rule for r in ledger.domain_rules]),
                    ("已否决做法", [f"{r.belief}（原因：{r.reason}）" for r in ledger.rejected]),
                    ("暂定假设", [a.text for a in ledger.assumptions]), ("待确认", ledger.open_gaps)]
    lines = [f"# 交接简报 v{version}" if source == "brief" else "# 意图账本交接简报"]
    for title, values in sections:
        body = "\n".join("- " + v for v in values) if isinstance(values, list) else values
        lines.extend(["", "## " + title, body or "尚未记录"])
    return dict(markdown="\n".join(lines), intent_version=version, source=source)
