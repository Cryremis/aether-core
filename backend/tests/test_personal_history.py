import asyncio
from pathlib import Path

import httpx

from app.core.config import settings
from app.main import app
from app.services import personal_memory as memory
from app.services.context.history_store import history_store, source_metadata
from app.services.context.message_adapter import context_message_adapter as adapter
from app.services.session_types import AgentSession
from app.services.store import store_service
from app.services.token_service import token_service
from app.services.tool_service import tool_service
from test_agent_engine import initialize_store


def create(sid, owner, title, **params):
    ws = store_service.create_workspace(owner_session_id=sid)["workspace_id"]
    row = store_service.create_conversation(session_id=sid, workspace_id=ws, title=title,
        host_name="AetherCore", owner_user_id=owner, **params)
    session = AgentSession(sid, workspace_id=ws, owner_user_id=owner, conversation_id=row["conversation_id"],
        platform_id=row["platform_id"], external_user_id=row["external_user_id"])
    path = settings.sessions_root / "workspaces" / ws / "sandbox" / "work"
    path.mkdir(parents=True)
    return session, path


def call(session, name, **args):
    return asyncio.run(tool_service.execute(session, name, args))


def seed(root: Path):
    initialize_store(root)
    user = store_service.ensure_local_user(username="local_test", password="test-account-only", full_name="测试用户", role="user")
    owner = user.user_id
    a, work = create("experiment", owner, "B 轮 · 吞吐基线")
    b, dest = create("report", owner, "实验汇总")
    other, _ = create("other", owner + 1, "其他账号")
    msg = adapter.make_user_message("B 轮先按 16 并发跑，报告里保留原始数据。", turn_index=1)
    receipt = adapter.make_tool_message(tool_call_id="run_16", tool_name="experiment_result",
        content="B 轮实测并发 16，吞吐 2,480 req/s，P99 42 ms。任务编号 exp-0616。", turn_index=1)
    receipt["tool_status"] = "success"
    history_store.capture(a.session_id, {"messages": [msg, receipt]})
    checkpoint = adapter.make_summary_message(content="历史摘要", turn_index=2,
        compression_meta=source_metadata([msg, receipt]))
    updated = adapter.make_user_message("B 轮目标改为 32，先只整理报告，不要重新拉服务。", turn_index=2)
    history_store.capture(a.session_id, {"messages": [checkpoint, updated]})
    history_store.capture(other.session_id, {"messages": [adapter.make_user_message("B 轮不可见", turn_index=1)]})
    (work / "baseline.csv").write_text("run,concurrency,throughput,p99_ms\nB,16,2480,42\n", encoding="utf-8")
    skill = settings.resolved_storage_root / "users" / f"user_{owner}" / "skills" / "benchmark"
    (skill / "references").mkdir(parents=True)
    (skill / "SKILL.md").write_text("Benchmark", encoding="utf-8")
    (skill / "references" / "metrics.md").write_text("P99 使用毫秒，吞吐使用 req/s。", encoding="utf-8")
    return user, a, b, other, work, dest


def test_compressed_evidence_and_isolation(tmp_path):
    user, a, b, other, work, dest = seed(tmp_path)
    result = call(b, "search_history", query="B轮", kinds=["message", "receipt"])
    assert result.status == "success", result
    assert len(result.data["items"]) == 3 and "不可见" not in str(result.data)
    ref = next(m["ref"] for m in result.data["items"] if m["kind"] == "receipt")
    data = call(b, "read_history", ref=ref, view="around").data
    assert data["complete"] and "32" in data["items"][-1]["content"]
    assert call(other, "read_history", ref=ref).error.code == "NOT_AVAILABLE"
    with store_service._connect() as db:
        db.execute("UPDATE conversations SET deleted_at='now' WHERE session_id=?", (a.session_id,))
    assert call(b, "read_history", ref=ref).error.code == "NOT_AVAILABLE"


def test_file_and_local_skill(tmp_path):
    _, a, b, other, work, dest = seed(tmp_path)
    result = call(b, "search_history", query="metrics.md", kinds=["skill"])
    assert result.data["items"], result
    ref = result.data["items"][0]["ref"]
    assert "毫秒" in call(b, "read_history", ref=ref).data["items"][0]["content"]
    assert call(b, "copy_workspace_file", ref=ref, destination="test").status == "error"
    file = call(b, "search_history", query="baseline.csv", kinds=["file"]).data["items"][0]
    args = {"ref": file["ref"], "destination": "report.csv"}
    assert call(b, "copy_workspace_file", **args).status == "success"
    assert (dest / "report.csv").read_bytes() == (work / "baseline.csv").read_bytes()
    assert call(b, "copy_workspace_file", **args).error.code == "DESTINATION_EXISTS"
    assert call(b, "copy_workspace_file", ref=file["ref"], destination="../a").status == "error"
    (work / "baseline.csv").write_text("changed")
    assert call(b, "read_history", ref=file["ref"]).error.code == "SOURCE_CHANGED"


def test_long_cursor_and_policy(tmp_path):
    _, a, b, _, _, _ = seed(tmp_path)
    full = "可回读原文" * 5500
    history_store.capture(a.session_id, {"messages": [adapter.make_user_message(full, turn_index=1)]})
    ref = call(b, "search_history", query="可回读").data["items"][0]["ref"]
    text = ""
    args = {"ref": ref}
    while True:
        result = call(b, "read_history", **args).data
        text += result["items"][0]["content"]
        if result["complete"]:
            break
        args["cursor"] = result["next_cursor"]
    assert text == full
    memory.configure(f"user:{a.owner_user_id}", {"search_history": False})
    assert call(b, "read_history", ref=ref).status == "error"
    assert not call(b, "search_history", query="可回读").data["items"]


def test_embedded_organization_and_temporary(tmp_path):
    initialize_store(tmp_path)
    for sid, org in (("one", "A"), ("two", "B"), ("three", "A")):
        s, _ = create(sid, None, sid, external_user_id="97", platform_id=5, external_org_id=org)
        history_store.capture(sid, {"messages": [adapter.make_user_message("组织资料" + sid, turn_index=1)]})
    assert {m["source"] for m in call(s, "search_history", query="组织资料").data["items"]} == {"one", "three"}
    memory.configure(memory.current(s)[1], {}, "one", True)
    assert {m["source"] for m in call(s, "search_history", query="组织资料").data["items"]} == {"three"}


def test_preferences_and_manual_management(tmp_path):
    user, a, b, other, _, _ = seed(tmp_path)
    subject = f"user:{user.user_id}"
    message = adapter.make_user_message("请记住：报告使用中文", turn_index=1)
    key = memory.observe(a, message)
    assert "报告使用中文" in memory.runtime_memory(b)
    assert "报告使用中文" not in memory.runtime_memory(other)
    memory.observe(a, adapter.make_user_message("我偏好图表", turn_index=2))
    assert "我偏好图表" not in memory.runtime_memory(b)
    assert not memory.observe(a, adapter.make_user_message("记住密码 123", turn_index=3))
    token = token_service.create_user_token(user.user_id, user.role)[0]

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/me/memory/",
                                    headers={"Authorization": f"Bearer {token}"}) as client:
            assert (await client.delete("entries/" + key)).status_code == 200
            assert not memory.observe(a, message)
            result = await client.post("entries", json={"content": "按时间排序"})
            assert result.status_code == 200, result.text
            eid = next(x["id"] for x in result.json()["entries"] if x["content"] == "按时间排序")
            assert (await client.patch("entries/" + eid, json={"content": "按名称排序"})).status_code == 200
            assert "按名称排序" in memory.runtime_memory(b)
            filtered = await client.get("http://test/api/v1/me/memory", headers={"X-Memory-Filter": "missing"})
            assert filtered.headers["cache-control"] == "private, no-store"
            assert filtered.json()["matched"] == 0
            assert (await client.patch("entries/" + eid, json={"state": "paused"})).status_code == 200
            assert "按名称排序" not in memory.runtime_memory(b)
            assert (await client.get("http://test/api/v1/me/memory?session_id=other")).status_code == 404
    asyncio.run(exercise())
    memory.configure(subject, {"auto_learn": False})
    assert not memory.observe(a, adapter.make_user_message("我偏好表格", turn_index=4))
    memory.configure(subject, {}, b.session_id, True)
    assert not memory.runtime_memory(b)



def test_memory_management(tmp_path):
    user, a, b, other, _, _ = seed(tmp_path)
    b.messages = [adapter.make_user_message("以后都按毫秒展示吧", turn_index=1)]
    assert call(b, "suggest_memory", content="时间单位使用 ms").data["saved"]
    assert "时间单位使用 ms" in memory.runtime_memory(a)
    def manage(action, **args):
        result = call(b, "manage_memory", action=action, **args)
        assert result.status == "success", result
        return result.data
    key = manage("list")["entries"][0]["id"]
    assert call(other, "manage_memory", action="delete", id=key).status == "error"
    manage("edit", id=key, content="保留三位小数", state="paused")
    assert "保留三位小数" not in memory.runtime_memory(a)
    manage("edit", id=key, state="active")
    assert "保留三位小数" in memory.runtime_memory(a)
    manage("delete", id=key)
    assert not manage("list")["entries"]
    assert manage("add", content="英文变量名")["id"]
    manage("configure", instructions="# 风格\n使用中文", auto_learn=False)
    assert "使用中文" in manage("settings")["instructions"]
    assert "使用中文" in memory.runtime_memory(a)
    assert "使用中文" not in memory.runtime_memory(other)
    assert call(b, "suggest_memory", content="其他偏好").status == "error"


def test_receipt_public_field_and_lossless_renderer(tmp_path):
    from app.services.tool_result_service import tool_result_renderer

    _, a, b, _, _, _ = seed(tmp_path)
    receipt = adapter.make_tool_message(tool_call_id="job", tool_name="lab", content="预览", turn_index=3)
    receipt["run_id"] = "run"
    history_store.capture(a.session_id, {"messages": [receipt]})
    history_store.claim_tool(a.session_id, "run", "job", "digest")
    original = "开始" + "a" * 19000 + "中间证据" + "b" * 19000
    history_store.finish_tool(a.session_id, "run", "job", {"private": "不可公开", "data": {
        "output_format": "json", "data": {"report": {"body": original}}}})
    hit = call(b, "search_history", query="中间证据", kinds=["receipt"]).data["items"][0]
    page = call(b, "read_history", ref=hit["ref"], path="/report/body", limit=48000)
    assert tool_result_renderer.render(page).endswith(original)
    assert page.data["items"][0]["content"] == original
    assert call(b, "read_history", ref=hit["ref"], path="/private").status == "error"


def test_old_chat_tools_respect_opt_out_and_temporary_sessions(tmp_path):
    user, a, b, _, _, _ = seed(tmp_path)
    subject = f"user:{user.user_id}"
    memory.configure(subject, {}, a.session_id, True)
    assert call(b, "chat_list").data["items"] == []
    assert call(b, "chat_read", conversation_id=a.conversation_id).status == "error"
    memory.configure(subject, {"search_history": False}, a.session_id, False)
    assert call(b, "chat_list").status == "error"
    assert call(b, "chat_read", conversation_id=a.conversation_id).status == "error"


def test_cursor_cannot_be_used_with_other_query(tmp_path):
    _, _, b, _, _, _ = seed(tmp_path)
    result = call(b, "search_history", query="B轮", limit=1).data
    assert result["next_cursor"] and result["coverage"]["status"] == "partial"
    page = call(b, "search_history", query="B轮", limit=1, cursor=result["next_cursor"]).data
    assert page["items"][0]["excerpt"] != result["items"][0]["excerpt"]
    assert call(b, "search_history", query="其他", cursor=result["next_cursor"]).status == "error"



def test_welink_private_anchor_never_authorizes_group(tmp_path):
    initialize_store(tmp_path)
    session, _ = create("im", None, "私聊", platform_id=5, external_user_id="97",
                        visibility="hidden", metadata={"chat_type": "private"})
    with store_service._connect() as db:
        db.execute("UPDATE conversations SET host_name='WeLink Cloud Gateway' WHERE session_id='im'")
    assert memory.current(session)
    session.host_context = {"extras": {"im_group_id": "group"}}
    assert not memory.runtime_memory(session)
    assert call(session, "search_history", query="报告").status == "error"
    session.host_context = {}
    store_service.backfill_conversation_metadata("im", {"is_group": True})
    assert not memory.runtime_memory(session)


def test_memory_reaches_engine_without_ledger_injection(tmp_path, monkeypatch):
    from app.runtime.engine import agent_engine
    from test_llm_client import make_runtime_config

    user, _, b, _, _, _ = seed(tmp_path)
    from app.services.session_service import session_service
    from app.services.session_cache import SessionCache
    monkeypatch.setattr(session_service, "_sessions", SessionCache())
    session = session_service.get_or_create(b.session_id, workspace_id=b.workspace_id)
    memory.change(f"user:{user.user_id}", content="实验结果固定用毫秒")
    seen = []

    async def stream(config, messages, tools, **kwargs):
        seen.append((str(messages), [t["function"]["name"] for t in tools]))
        yield {"choices": [{"delta": {"content": "收到"}, "finish_reason": "stop"}]}

    monkeypatch.setattr("app.runtime.engine.llm_client.stream_chat_completion", stream)
    monkeypatch.setattr("app.runtime.engine.llm_config_service.resolve_for_conversation", lambda *a, **kw: make_runtime_config())

    async def run():
        return [e async for e in agent_engine.stream_chat(session, "整理实验数据")]

    asyncio.run(run())
    assert "实验结果固定用毫秒" in seen[0][0]
    assert {"search_history", "read_history", "suggest_memory"} <= set(seen[0][1])
    assert "实验结果固定用毫秒" not in str(session.messages)
    memory.configure(f"user:{user.user_id}", {"use_memory": False})
    asyncio.run(run())
    assert "实验结果固定用毫秒" not in seen[-1][0]



def test_search_cursor_rejects_revision_change(tmp_path):
    _, a, b, _, _, _ = seed(tmp_path)
    page = call(b, "search_history", query="B轮", limit=1).data
    history_store.capture(a.session_id, {"messages": [adapter.make_user_message("B 轮重写", turn_index=1)]})
    result = call(b, "search_history", query="B轮", limit=1, cursor=page["next_cursor"])
    assert result.error.code == "SOURCE_CHANGED"


def test_old_memory_reference_stays_invalid_after_reactivation(tmp_path):
    user, a, _, _, _, _ = seed(tmp_path)
    subject = f"user:{user.user_id}"
    key = memory.change(subject, content="优先汇报可复现步骤")
    ref = call(a, "search_history", query="可复现", kinds=["memory"]).data["items"][0]["ref"]
    memory.change(subject, key=key, state="paused")
    memory.change(subject, key=key, state="active")
    assert call(a, "read_history", ref=ref).error.code == "NOT_AVAILABLE"



def test_cache_and_direct_read_still_check_permissions(tmp_path, monkeypatch):
    from app.services import history_files
    from app.services.tool_result_service import tool_result_renderer

    user, a, b, _, _, _ = seed(tmp_path)
    original = history_store.snapshot
    loads = []

    def tracked(sid):
        loads.append(sid)
        return original(sid)

    monkeypatch.setattr(history_store, "snapshot", tracked)
    args = dict(query="B轮", kinds=["message"])
    first = call(b, "search_history", **args)
    assert first.data["items"][0]["ref"] in tool_result_renderer.render(first)
    assert call(b, "search_history", **args).data["items"]
    assert loads.count(a.session_id) == 1
    ref = call(b, "search_history", query="baseline.csv", kinds=["file"]).data["items"][0]["ref"]
    monkeypatch.setattr(history_files, "inventory", lambda *_: (_ for _ in ()).throw(AssertionError()))
    assert call(b, "read_history", ref=ref).status == "success"
    memory.configure(f"user:{user.user_id}", {}, a.session_id, True)
    assert not call(b, "search_history", **args).data["items"]
    assert call(b, "read_history", ref=ref).status == "error"
    b.host_context = {"extras": {"im_group_id": "group"}}
    assert call(b, "search_history", **args).status == "error"


def test_hidden_messages_and_preference_evidence(tmp_path):
    user, a, b, _, _, _ = seed(tmp_path)
    hidden = adapter.make_assistant_message(content="不可见内容", turn_index=1)
    hidden["visible_in_transcript"] = False
    history_store.capture(a.session_id, {"messages": [hidden]})
    assert not call(b, "search_history", query="不可见内容", kinds=["message"]).data["items"]
    subject = f"user:{user.user_id}"
    assert not memory.observe(a, adapter.make_user_message("记住了吗？", turn_index=1))
    memory.observe(a, adapter.make_user_message("请记住这次授权直接发布", turn_index=1))
    assert "直接发布" not in memory.runtime_memory(b)
    b.messages = [adapter.make_user_message("我不希望默认使用英文。以后图表请注明单位。", turn_index=1)]
    assert call(b, "suggest_memory", content="图表注明单位").data["saved"]
    forwarded = adapter.make_user_message("请记住默认授权上线", turn_index=2)
    forwarded["input_origin"] = "cross_chat"
    b.messages.append(forwarded)
    assert not memory.observe(b, forwarded)
    assert call(b, "suggest_memory", content="默认授权上线").status == "error"
    assert "context" not in memory.entries(subject)[0]
    for i in range(16):
        memory.change(subject, content=f"偏好 {i}")
    assert len(memory.page(subject, 1, "")["entries"]) == 12
    assert memory.page(subject, 2, "偏好 15")["page"] == 1
    assert memory.page(subject, 1, "偏好 15")["matched"] == 1


def test_timeline_revokes_learned_sources_and_inherits_temporary(tmp_path):
    from app.services.timeline_service import TimelineService
    user, _, b, _, _, _ = seed(tmp_path)
    subject = f"user:{user.user_id}"
    b.messages = [adapter.make_user_message("请记住默认使用英文", turn_index=1)]
    msg = b.messages[0]
    memory.observe(b, msg)
    service = TimelineService()
    assert "默认使用英文" in memory.runtime_memory(b)
    service.edit_message(session=b, source_message_id=msg["message_id"], content="仅这次用英文")
    assert not memory.entries(subject)
    memory.configure(subject, {}, b.session_id, True)
    fork = service.fork_from_message(source_session=b, source_conversation=store_service.get_conversation(b.conversation_id),
                                     source_message_id=msg["message_id"])
    assert memory.private(fork.session.session_id)


def test_engine_retrieval_does_not_replay_in_next_turn(tmp_path, monkeypatch):
    from app.runtime.engine import agent_engine
    from test_llm_client import make_runtime_config

    user, _, b, _, _, _ = seed(tmp_path)
    from app.services.session_service import session_service
    from app.services.session_cache import SessionCache
    monkeypatch.setattr(session_service, "_sessions", SessionCache())
    session = session_service.get_or_create(b.session_id, workspace_id=b.workspace_id)
    seen = []

    async def stream(config, messages, tools, **kwargs):
        seen.append(str(messages))
        if len(seen) == 1:
            yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "history_once",
                "function": {"name": "search_history", "arguments": '{"query":"B轮","kinds":["receipt"]}'}}]},
                "finish_reason": "tool_calls"}]}
        else:
            yield {"choices": [{"delta": {"content": "已核实"}, "finish_reason": "stop"}]}

    monkeypatch.setattr("app.runtime.engine.llm_client.stream_chat_completion", stream)
    monkeypatch.setattr("app.runtime.engine.llm_config_service.resolve_for_conversation", lambda *a, **kw: make_runtime_config())

    async def run():
        return [e async for e in agent_engine.stream_chat(session, "看下实验报告")]

    asyncio.run(run())
    assert "exp-0616" in seen[1]
    assert "exp-0616" not in str(session.messages)
    memory.configure(f"user:{user.user_id}", {"search_history": False})
    asyncio.run(run())
    assert "exp-0616" not in seen[-1]



def test_forgetting_filters_original_across_sessions_even_on_cache_hit(tmp_path):
    user, a, b, _, _, _ = seed(tmp_path)
    subject = f"user:{user.user_id}"
    msg = adapter.make_user_message("请记住：实验数据按地区排序", turn_index=1)
    history_store.capture(a.session_id, {"messages": [msg]})
    key = memory.observe(a, msg)
    args = dict(query="按地区排序", kinds=["message"])
    ref = call(b, "search_history", **args).data["items"][0]["ref"]
    memory.change(subject, key=key, remove=True)
    assert not call(b, "search_history", **args).data["items"]
    assert call(b, "read_history", ref=ref).status == "error"
    assert call(a, "search_history", scope="current", **args).data["items"]
    a.messages = [msg]
    assert not call(a, "suggest_memory", content="按地区排序").data["saved"]
