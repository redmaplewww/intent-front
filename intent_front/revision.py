import re


def revision(text):
    return bool(re.search(r"改口|改成|改为|改回|只改|修改|修订|纠正|撤掉|撤去|移除|取消|去掉|删掉|不要.{1,16}只|换成|改标题|改.{0,6}(标题|首行)|原后端|后端继续|保留.{0,8}其余", text))


def validate_revision(session, msg, step):
    artifact = session.current_artifact
    if not artifact or not revision(msg.text):
        return
    # Let the model rewrite the whole compound clause, preserving its other constraints.
    title = re.compile("标题|首行|第一行")
    patch = step.ledger_patch
    if (title.search(msg.text) and any(title.search(t) for t in patch.add_confirmed)
            and any(title.search(c.text) and c.id not in patch.replace_confirmed
                    for c in session.ledger.confirmed)):
        raise ValueError("请按旧条目 ID 用 replace_confirmed 修改标题，保留同条中其余约束。")
    if step.next_action == "reply_human_only" and any(
        re.search("原文|原稿|全文|上一版", gap) for gap in patch.open_gaps
    ):
        raise ValueError("原后端已有交付快照。请依据现有原稿复核真正的缺口，可执行的修订派给原后端。")


def presentation(session, active_turn=None):
    run = session.runs[-1] if session.runs else None
    progress = ""
    if run and run.status in {"running", "waiting_decision"}:
        progress = next((e.data.get("summary", "") for e in reversed(session.events)
                         if e.kind == "backend.progress" and e.data.get("run_id") == run.run_id
                         and e.data.get("intent_version") == run.intent_version), "")
    notice = ""
    if session.current_artifact and active_turn:
        msg, task = active_turn
        version = session.current_artifact.intent_version
        if not task.done() and msg.status in {"received", "replied"}:
            receipt = next((e for e in reversed(session.events) if e.kind == "message.received"), None)
            if receipt and receipt.data.get("msg_id") == msg.msg_id and receipt.data.get("revision_of") == version:
                notice = f"改口处理中，此为改口前 v{version} 产物"
    return {"progress": progress, "artifact_notice": notice}
