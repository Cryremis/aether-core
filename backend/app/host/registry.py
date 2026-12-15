# backend/app/host/registry.py
from app.schemas.host import HostBindRequest
from app.services.platform_baseline_service import platform_baseline_service
from app.services.session_service import session_service
from app.services.store import store_service
from app.services.token_service import token_service
from app.services.tool_catalog_service import ToolCatalogConflictError, tool_catalog_service


def _to_dict(item):
    if isinstance(item, dict):
        return item
    return item.model_dump()


class HostRegistry:
    """维护宿主平台与 AetherCore 会话之间的绑定关系。"""

    def bind(self, request: HostBindRequest, *, platform: dict[str, object]) -> dict:
        external_user_id = request.context.user.get("id") or request.context.user.get("account_id")
        if not external_user_id:
            raise ValueError("context.user.id 或 context.user.account_id 不能为空")
        external_user_name = request.context.user.get("name", "Host User")
        metadata = {"external_user_name": external_user_name}
        # WeLink 首次绑定明确提供群标识，交互续跑可能省略，不能据此把群误判为私聊。
        if "welink" in request.host_name.lower() and "im_group_id" in request.context.extras:
            if request.context.extras["im_group_id"]:
                metadata["is_group"] = True
            else:
                metadata["chat_type"] = "private"
        if request.context.page.get("channel") == "welink" and request.context.page.get("im_group_id"):
            metadata["is_group"] = True
        if request.tool_refresh_revision is not None and (
            not request.session_id or not request.conversation_id or "tools" not in request.model_fields_set
        ):
            raise ValueError("刷新工具需要提供原会话 ID、对话 ID 和完整的来源工具列表")

        if request.session_id:
            conversation = store_service.get_conversation_by_session(request.session_id)
        elif request.conversation_id:
            conversation = store_service.get_conversation(request.conversation_id)
        else:
            conversation = store_service.find_host_conversation(
                platform_id=int(platform["platform_id"]),
                external_user_id=str(external_user_id),
                conversation_key=request.conversation_key,
                conversation_id=request.conversation_id,
            )

        # 显式 ID 只能选择已有会话；归属校验失败时必须拒绝，
        # 不得继续创建会话或修改宿主状态。
        if request.session_id or request.conversation_id:
            if (conversation is None
                or conversation.get("deleted_at") is not None
                or conversation.get("platform_id") != platform["platform_id"]
                or conversation.get("external_user_id") != str(external_user_id)
                or (request.conversation_id and conversation.get("conversation_id") != request.conversation_id)
            ):
                raise ValueError("目标会话不存在、已删除或与当前平台、用户、对话不匹配")

        if request.tool_refresh_revision is not None:
            session = session_service.get_or_create(conversation["session_id"])
            if store_service.get_active_agent_run_for_session(session.session_id):
                raise ToolCatalogConflictError("当前会话正在执行，请等待当前任务结束后刷新工具")
            result = tool_catalog_service.replace(
                session,
                [_to_dict(item) for item in request.tools],
                source_id=request.tool_source_id,
                replace_all=False,
                expected_revision=request.tool_refresh_revision,
            )
            if result.changed:
                session_service.persist(session)
            return {
                "session_id": session.session_id,
                "conversation_id": conversation["conversation_id"],
                "tool_catalog_refresh": {
                    "revision": result.revision,
                    "added": len(result.added),
                    "updated": len(result.updated),
                    "removed": len(result.removed),
                },
            }

        if conversation is None:
            session = session_service.get_or_create()
            conversation = store_service.create_conversation(
                session_id=session.session_id,
                title="新对话",
                host_name=request.host_name,
                platform_id=int(platform["platform_id"]),
                external_user_id=str(external_user_id),
                external_org_id=request.external_org_id,
                conversation_key=request.conversation_key,
                visibility=request.visibility,
                metadata=metadata,
            )
            platform_baseline_service.materialize_to_session(str(platform["platform_key"]), session)
        else:
            if request.session_id and request.session_id != conversation["session_id"]:
                raise ValueError("session_id 与现有会话绑定不一致")
            session = session_service.get_or_create(conversation["session_id"])
            expected_baseline_root = str(
                platform_baseline_service.ensure_platform_root(str(platform["platform_key"])).resolve()
            )
            if session.baseline_root != expected_baseline_root:
                platform_baseline_service.materialize_to_session(str(platform["platform_key"]), session)

            # 回填缺失的 external_user_name: 会话可能由 engine 运行时自动创建(不写用户名),
            # bind 复用时补写,确保管理界面能显示用户名而非 fallback 到 external_user_id
            store_service.backfill_conversation_metadata(
                conversation["session_id"],
                metadata,
            )

        replace_all_tools = request.tool_update_mode == "replace_all" or (
            request.tool_update_mode == "replace_all_if_source_missing"
            and request.tool_source_id not in session.host_tool_collections
        )
        session_service.attach_host(
            session=session,
            host_name=request.host_name,
            context=_to_dict(request.context),
            tools=[_to_dict(item) for item in request.tools],
            skills=[
                {
                    **_to_dict(item),
                    "source": "host",
                }
                for item in request.skills
            ],
            system_prompts=[_to_dict(item) for item in request.system_prompts],
            apis=[_to_dict(item) for item in request.apis],
            tool_source_id=request.tool_source_id,
            replace_all_tools=replace_all_tools,
            tool_refresh_policy=request.tool_refresh_policy,
        )

        session.conversation_id = conversation["conversation_id"]
        session_service.persist(session)
        store_service.sync_external_user(int(platform["platform_id"]), str(external_user_id), request.context.user)

        token, _ = token_service.create_embed_token(
            platform_id=int(platform["platform_id"]),
            conversation_id=conversation["conversation_id"],
            external_user_id=str(external_user_id),
            external_org_id=conversation.get("external_org_id"),
        )

        return {
            "platform_key": platform["platform_key"],
            "host_name": request.host_name,
            "session_id": session.session_id,
            "workspace_id": session.workspace_id,
            "conversation_id": conversation["conversation_id"],
            "conversation_key": conversation.get("conversation_key"),
            "token": token,
            "tool_count": len(request.tools),
            "tool_catalog_revision": session.host_tools_revision,
            "tool_catalog_fingerprint": session.host_tools_fingerprint,
            "skill_count": len(request.skills),
            "api_count": len(request.apis),
        }


host_registry = HostRegistry()
