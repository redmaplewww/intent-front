import asyncio
from intent_front.ledger import apply_patch
from intent_front.models import BackendEvent, DomainRuleItem, IntentLedger, LedgerPatch, Message
from intent_front.server import create_app


def test_normalized_confirmed_dedup():
    ledger = IntentLedger(domain_rules=[DomainRuleItem(id="r",rule="须 MRB 复核",source_ref="spec")])
    patch = LedgerPatch(add_confirmed=["须mrb复核","使用 ＳＰＣ","spc"])
    result = apply_patch(ledger,patch,"m1")
    assert [item.text for item in result.confirmed] == ["使用 ＳＰＣ"]
    assert apply_patch(result,patch,"m2").confirmed == result.confirmed


def test_compact_history_keeps_entire_pending_batch(tmp_path):
    async def scenario():
        svc = create_app(tmp_path).state.service
        try:
            session = svc.create()
            session.ledger = apply_patch(session.ledger,LedgerPatch(add_confirmed=["MRB"]), "first")
            session.messages = [Message(msg_id=str(i),role="user",text=f"消息{i}",
                                        status="replied" if i<5 else "merged") for i in range(15)]
            session.messages[-1].status = "received"
            session.current_artifact = BackendEvent(kind="artifact_ready",run_id="run",intent_version=1,
                                                    artifact_content="长"*8000)
            ctx = svc.context(session,session.messages[-1],[],set())
            assert [m["msg_id"] for m in ctx["messages"]] == ["0",*map(str,range(7,15))]
            assert [m["msg_id"] for m in ctx["pending_user_messages"]] == list(map(str,range(5,15)))
            assert ctx["delivered_artifact"]["content_excerpt"] == "长"*2000
            assert "confirmed" not in ctx["delivered_artifact"]
        finally:
            await svc.close()
    asyncio.run(scenario())
