from typing import Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import AuthContext, can_access_embedded_conversation, get_auth_context
from app.services import personal_memory as memory
from app.services.store import store_service

router = APIRouter(prefix="/api/v1/me/memory", tags=["personal memory"])


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instructions: str | None = Field(default=None, max_length=16384)
    use_memory: bool | None = None
    auto_learn: bool | None = None
    search_history: bool | None = None
    temporary: bool | None = None


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str | None = Field(default=None, max_length=4096)
    state: Literal["active", "paused"] | None = None


def identity(response: Response, session_id: str | None = None, auth: AuthContext = Depends(get_auth_context),
             page: int = Query(1, ge=1), x_memory_filter: str = Header("", max_length=6144)):
    response.headers["Cache-Control"] = "private, no-store"
    q = unquote(x_memory_filter)
    if len(q) > 512:
        raise HTTPException(400, "搜索内容过长")
    if auth.user:
        subject = f"user:{auth.user.user_id}"
    elif auth.kind == "embed":
        anchor = store_service.get_conversation(auth.conversation_id)
        if not anchor or not can_access_embedded_conversation(auth, anchor):
            raise HTTPException(403, "身份已失效")
        try:
            subject = memory.subject_for(anchor, anchor=True)
        except memory.Unavailable:
            raise HTTPException(403, "此渠道不可使用私人记忆") from None
    else:
        raise HTTPException(401, "需要登录")
    if session_id:
        try:
            if memory.subject_for(store_service.get_conversation_by_session(session_id), anchor=True) != subject:
                raise memory.Unavailable()
        except memory.Unavailable:
            raise HTTPException(404, "会话不可用") from None
    return subject, session_id, page, q


@router.get("")
def show(owner=Depends(identity)):
    subject, session_id, page, query = owner
    return {"instructions": memory.instructions(subject), "settings": memory.preferences(subject) | {"temporary": bool(session_id and memory.private(session_id))},
            **memory.page(subject, page, query)}


@router.patch("")
def configure(options: Options, owner=Depends(identity)):
    subject, session_id, page, query = owner
    if options.temporary is not None and not session_id:
        raise HTTPException(400, "请先打开会话")
    memory.configure(subject, options.model_dump(exclude_none=True), session_id, options.temporary)
    return show(owner)


def mutate(owner, **kwargs):
    try:
        memory.change(owner[0], **kwargs)
    except memory.Unavailable:
        raise HTTPException(404, "记忆不可用") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return show(owner)


@router.post("/entries")
def create(entry: Entry, owner=Depends(identity)):
    return mutate(owner, **entry.model_dump())


@router.patch("/entries/{key}")
def update(key: str, entry: Entry, owner=Depends(identity)):
    return mutate(owner, key=key, **entry.model_dump())


@router.delete("/entries/{key}")
def remove(key: str, owner=Depends(identity)):
    return mutate(owner, key=key, remove=True)
