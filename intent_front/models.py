"""Data contracts for the intent frontend."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EntityRule(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    rule: str = Field(min_length=1, max_length=400)


class HandoffRule(StrictModel):
    downstream: str = Field(min_length=1, max_length=120)
    requirement: str = Field(min_length=1, max_length=400)


class GoldenCase(StrictModel):
    id: str = Field(min_length=1, max_length=40)
    kind: Literal["normal", "exception"]
    summary: str = Field(min_length=1, max_length=500)
    expected: str = Field(min_length=1, max_length=400)


class WorkScopeProfile(StrictModel):
    scope_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    domain: str = Field(min_length=1, max_length=120)
    role: str = Field(min_length=1, max_length=200)
    entities: list[EntityRule] = Field(default_factory=list, max_length=20)
    handoff: HandoffRule | None = None
    local_exceptions: list[str] = Field(default_factory=list, max_length=20)
    golden_cases: list[GoldenCase] = Field(default_factory=list, max_length=20)
    out_of_scope: list[str] = Field(default_factory=list, max_length=20)
    updated_at: float = 0.0


class ConfirmedItem(StrictModel):
    id: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=400)
    source_msg_id: str


class AssumptionItem(StrictModel):
    id: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=400)
    kind: Literal["guess", "delegated"] = (
        "guess"  # delegated = "这次你定"，永不升格为长期规则
    )


class DomainRuleItem(StrictModel):
    id: str = Field(min_length=1, max_length=40)
    rule: str = Field(min_length=1, max_length=400)
    source_ref: str


class RejectedItem(StrictModel):
    id: str = Field(min_length=1, max_length=40)
    belief: str = Field(min_length=1, max_length=300)
    reason: str = Field(min_length=1, max_length=300)
    source_msg_id: str


class IntentLedger(StrictModel):
    goal: str = ""
    confirmed: list[ConfirmedItem] = Field(default_factory=list)
    assumptions: list[AssumptionItem] = Field(default_factory=list)
    domain_rules: list[DomainRuleItem] = Field(default_factory=list)
    rejected: list[RejectedItem] = Field(default_factory=list)
    open_gaps: list[str] = Field(default_factory=list)


class LedgerPatch(StrictModel):
    goal: str | None = None
    add_confirmed: list[str] = Field(default_factory=list, max_length=8)
    replace_confirmed: dict[str, str] = Field(
        default_factory=dict
    )  # old_id -> new_text
    add_assumptions: list[AssumptionItem] = Field(default_factory=list, max_length=6)
    remove_assumption_ids: list[str] = Field(default_factory=list, max_length=6)
    add_domain_rules: list[DomainRuleItem] = Field(default_factory=list, max_length=6)
    add_rejected: list[dict[str, str]] = Field(
        default_factory=list,
        max_length=6,
        description='每项恰有 belief 和 reason 两个字符串字段，例如 {"belief":"旧方案","reason":"用户已否决"}。',
    )
    open_gaps: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def check_rejections(self):
        for item in self.add_rejected:
            if item.keys() != {"belief", "reason"}:
                raise ValueError("add_rejected 每项必须包含且仅包含 belief、reason")
            RejectedItem(id="check", source_msg_id="", **item)
        return self


class ScopeUpdateProposal(StrictModel):
    """仅当检测到用户可能改变长期业务规则时提出，绝不自动落盘（G4）"""

    summary: str = Field(min_length=1, max_length=300)
    patch: dict[str, object]


class LRVStepOutput(StrictModel):
    thought_summary: str = Field(min_length=1, max_length=600)
    ledger_patch: LedgerPatch
    feynman_restate: str = Field(
        min_length=1, max_length=1000
    )  # 面向人的 2~3 句大白话复述（R）
    # G1：AI 直接判断对在途后端任务的影响
    backend_impact: Literal["none", "supersede", "parallel"] = "none"
    # G2：下一步出口选择
    next_action: Literal[
        "read_more_doc",  # 内环继续 L：需要读取某份未读授权资料
        "verify_cases",  # 内环进入 V：涉及业务规则，需用 golden_cases 撞击 R
        "reply_human_only",  # 退出内环：只出 R 给用户（纯讨论/缺关键信息/红线待拍板）
        "dispatch_draft",  # 退出内环：出 R + 异步派后端出可逆草稿（mode="draft"）
        "dispatch_execute",  # 退出内环：出 R + 异步派后端执行（mode="execute"）
        "reply_backend_decision",  # 回答后端抛回的 need_decision（G3）
    ]
    requested_doc_id: str | None = None
    decision_answer: str | None = None  # next_action == "reply_backend_decision" 时必填
    scope_proposal: ScopeUpdateProposal | None = None
    delta_from_prev: str = ""  # 相对上一版 IntentBrief 的增量变化说明
    done_when: str = ""

    @model_validator(mode="after")
    def check_answer(self):
        if (
            self.next_action == "reply_backend_decision"
            and not (self.decision_answer or "").strip()
        ):
            raise ValueError("decision_answer required")
        return self


class CaseViolation(StrictModel):
    case_id: str
    conflict: str = Field(min_length=1, max_length=400)
    suggested_fix: str = Field(min_length=1, max_length=400)


class CaseVerifyOutput(StrictModel):
    passed: bool
    checked_case_ids: list[str] = Field(default_factory=list)
    violations: list[CaseViolation] = Field(default_factory=list)
    remaining_subjective_unknowns: list[str] = Field(default_factory=list)


class IntentBrief(StrictModel):
    session_id: str
    intent_version: int = Field(ge=1)
    supersedes_version: int | None = None
    mode: Literal["draft", "execute"]
    goal: str = Field(min_length=1, max_length=500)
    must_keep: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    do_not: list[str] = Field(default_factory=list)
    delta_from_prev: str = ""
    done_when: str = ""


class RunRef(StrictModel):
    run_id: str
    intent_version: int
    status: Literal[
        "running", "waiting_decision", "completed", "interrupted", "failed"
    ] = "running"


class BackendEvent(StrictModel):
    run_id: str
    intent_version: int
    kind: Literal[
        "progress", "artifact_ready", "need_decision", "failed", "interrupted"
    ]
    summary: str = ""
    artifact_ref: str | None = None
    artifact_content: str | None = None
    question: str | None = None  # kind == "need_decision" 时必填
    context: str | None = None

    @model_validator(mode="after")
    def check_question(self):
        if self.kind == "need_decision" and not (self.question or "").strip():
            raise ValueError("question required")
        return self


class ScopeNotes(StrictModel):
    summary: str = Field(min_length=1, max_length=1500)


class Message(StrictModel):
    msg_id: str
    client_msg_id: str | None = None
    role: Literal["user", "system", "assistant"]
    text: str
    status: Literal["received", "merged", "replied", "failed", "interrupted"] = "received"
    error: str = ""
    run_id: str | None = None


class Document(StrictModel):
    doc_id: str
    title: str
    text: str


class PendingProposal(ScopeUpdateProposal):
    proposal_id: str


class PendingDispatch(StrictModel):
    dispatch_id: str
    mode: Literal["draft", "execute"]
    backend_impact: Literal["none", "supersede", "parallel"] = "supersede"
    brief: IntentBrief
    summary: str = ""


class FrontEvent(StrictModel):
    seq: int
    kind: str
    data: dict


class SessionSnapshot(StrictModel):
    session_id: str
    title: str = ""
    scope: WorkScopeProfile | None = None
    ledger: IntentLedger = Field(default_factory=IntentLedger)
    messages: list[Message] = Field(default_factory=list)
    docs: list[Document] = Field(default_factory=list)
    intent_version: int = 0
    runs: list[RunRef] = Field(default_factory=list)
    briefs: list[IntentBrief] = Field(default_factory=list)
    current_artifact: BackendEvent | None = None
    historical_artifacts: list[BackendEvent] = Field(default_factory=list)
    scope_proposal: PendingProposal | None = None
    pending_dispatch: PendingDispatch | None = None
    events: list[FrontEvent] = Field(default_factory=list)
