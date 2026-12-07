# backend/app/api/routes/skills.py
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from app.api.deps import AuthContext, get_auth_context
from app.api.routes.capabilities import _session_record
from app.schemas.common import ApiResponse
from app.services.platform_baseline_service import platform_baseline_service
from app.services.session_service import session_service
from app.services.skill_service import skill_service
from app.services.store import store_service

router = APIRouter(prefix="/api/v1/agent/skills", tags=["skills"])


def _ensure_embed_baseline(auth: AuthContext, conversation: dict, session) -> None:
    if auth.kind != "embed":
        return
    platform_id = conversation.get("platform_id")
    if platform_id is None:
        return
    platform = store_service.get_platform_by_id(int(platform_id))
    if platform is None:
        return
    expected_root = str(platform_baseline_service.ensure_platform_root(platform["platform_key"]).resolve())
    if session.baseline_root != expected_root:
        platform_baseline_service.materialize_to_session(platform["platform_key"], session)


def _ensure_session_access(session_id: str, auth: AuthContext):
    conversation = store_service.get_conversation_by_session(session_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if auth.kind == "user":
        if auth.user is None or conversation.get("owner_user_id") != auth.user.user_id:
            raise HTTPException(status_code=403, detail="无权访问该会话")
    elif auth.kind == "embed":
        if (
            conversation.get("platform_id") != auth.platform_id
            or conversation.get("external_user_id") != auth.external_user_id
        ):
            raise HTTPException(status_code=403, detail="无权访问该会话")
    else:
        raise HTTPException(status_code=401, detail="未授权")
    session = session_service.get_or_create(session_id)
    _ensure_embed_baseline(auth, conversation, session)
    return session


@router.get("")
def list_skills(session_id: str, auth: AuthContext = Depends(get_auth_context)) -> ApiResponse:
    session = _ensure_session_access(session_id, auth)
    items = [item.model_dump(mode="json") for item in skill_service.list_for_session(session)]
    return ApiResponse(message="技能列表", data=items)


@router.get("/preview")
def preview_skill(session_id: str, name: str, source: str, file_path: str | None = None,
                  auth: AuthContext = Depends(get_auth_context)) -> ApiResponse:
    conversation = _session_record(session_id, auth)
    try:
        session = session_service.read_skill_context(conversation)
        result = skill_service.inspect_skill(session, name, source, file_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ApiResponse(message="技能预览", data=result)


@router.post("/upload")
async def upload_skill(
    session_id: str,
    skill_file: UploadFile = File(...),
    auth: AuthContext = Depends(get_auth_context),
) -> ApiResponse:
    session = _ensure_session_access(session_id, auth)
    cards = skill_service.install_skill_upload(
        session=session,
        filename=skill_file.filename or "uploaded-skill.md",
        raw_bytes=await skill_file.read(),
    )
    return ApiResponse(
        message="技能上传成功",
        data={"items": [item.model_dump(mode="json") for item in cards]},
    )


@router.delete("/{skill_name:path}")
def delete_skill(session_id: str, skill_name: str, auth: AuthContext = Depends(get_auth_context)) -> ApiResponse:
    session = _ensure_session_access(session_id, auth)
    if not skill_service.delete_uploaded_skill(session, skill_name):
        raise HTTPException(status_code=404, detail="会话技能不存在")
    return ApiResponse(message="会话技能已删除", data={"name": skill_name})
