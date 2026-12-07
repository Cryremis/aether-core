# backend/app/api/routes/platforms.py
import sqlite3

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from app.api.deps import AuthContext, require_admin, require_platform_secret, require_system_admin
from app.schemas.common import ApiResponse
from app.schemas.platform import (
    EmbedBootstrapRequest,
    EmbedBootstrapResponse,
    PlatformAdminRecord,
    PlatformBaselineBulkImportResult,
    PlatformBaselineDirectoryRequest,
    PlatformBaselineMoveRequest,
    PlatformAdminAssignRequest,
    PlatformRegistrationRequestCreateRequest,
    PlatformRegistrationRequestSummary,
    PlatformRegistrationReviewRequest,
    PlatformBaselineWriteRequest,
    PlatformCreateRequest,
    PlatformSummary,
)
from app.services.platform_runtime_image_service import platform_runtime_image_service
from app.services.conversation_service import conversation_service
from app.services.platform_integration_service import platform_integration_service
from app.services.platform_baseline_service import platform_baseline_service
from app.services.market_skill_workspace import market_skill_workspace
from app.services.store import store_service

router = APIRouter(prefix="/api/v1/platforms", tags=["platforms"])


def _get_managed_platform(platform_id: int, auth: AuthContext) -> dict:
    platform = store_service.get_platform_by_id(platform_id)
    if platform is None:
        raise HTTPException(status_code=404, detail="平台不存在")
    if auth.role != "system_admin":
        if auth.user is None or not store_service.is_platform_admin(platform_id=platform_id, user_id=auth.user.user_id):
            raise HTTPException(status_code=403, detail="无权管理该平台")
    return platform


def _serialize_platform_summary(
    row: dict,
    *,
    owner_name: str | None = None,
    admins: list[dict] | None = None,
) -> dict:
    resolved_admins = admins if admins is not None else store_service.list_platform_admins(row["platform_id"])
    resolved_owner_name = owner_name
    if resolved_owner_name is None:
        owner = store_service.get_user_by_id(row["owner_user_id"])
        resolved_owner_name = owner.full_name if owner else "未知负责人"
    custom_image = str(row.get("sandbox_image") or "").strip() or None
    return PlatformSummary(
        platform_id=row["platform_id"],
        platform_key=row["platform_key"],
        display_name=row["display_name"],
        host_type=row["host_type"],
        description=row["description"],
        owner_user_id=row["owner_user_id"],
        owner_name=resolved_owner_name,
        host_secret=row["host_secret"],
        sandbox_image=custom_image,
        resolved_sandbox_image=custom_image or platform_runtime_image_service.resolve_for_platform(row["platform_id"]),
        sandbox_image_updated_at=row.get("sandbox_image_updated_at"),
        sandbox_proxy_enabled=bool(row.get("sandbox_proxy_enabled")),
        sandbox_proxy_http=str(row.get("sandbox_proxy_http") or ""),
        sandbox_proxy_https=str(row.get("sandbox_proxy_https") or ""),
        sandbox_proxy_all=str(row.get("sandbox_proxy_all") or ""),
        sandbox_proxy_no_proxy=str(row.get("sandbox_proxy_no_proxy") or ""),
        sandbox_proxy_inherit_host_proxy=bool(row.get("sandbox_proxy_inherit_host_proxy", True)),
        sandbox_proxy_updated_at=row.get("sandbox_proxy_updated_at"),
        created_at=row["created_at"],
        admin_user_ids=[int(item["user_id"]) for item in resolved_admins],
        admin_names=[str(item["full_name"]) for item in resolved_admins],
    ).model_dump(mode="json")


@router.post("")
def create_platform(
    request: PlatformCreateRequest,
    auth: AuthContext = Depends(require_system_admin),
) -> ApiResponse:
    assert auth.user is not None
    normalized_platform_key = request.platform_key.strip().lower()
    if normalized_platform_key == "standalone":
        raise HTTPException(status_code=409, detail='platform_key "standalone" 为系统内置保留平台')
    if request.host_type == "standalone":
        raise HTTPException(status_code=400, detail="独立平台为系统内置模式，新注册平台无需选择该类型")
    owner_user_id = request.owner_user_id or auth.user.user_id
    owner = store_service.get_user_by_id(owner_user_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="负责人管理员不存在")
    try:
        row = store_service.create_platform(
            platform_key=normalized_platform_key,
            display_name=request.display_name,
            host_type="embedded",
            description=request.description,
            owner_user_id=owner_user_id,
            assigned_by=auth.user.user_id,
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f'platform_key "{normalized_platform_key}" 已存在') from exc
    return ApiResponse(
        message="平台注册成功",
        data=_serialize_platform_summary(row),
    )


@router.post("/{platform_id}/admins")
def assign_platform_admin(
    platform_id: int,
    request: PlatformAdminAssignRequest,
    auth: AuthContext = Depends(require_system_admin),
) -> ApiResponse:
    _get_managed_platform(platform_id, auth)
    target_user = store_service.get_user_by_id(request.user_id)
    if target_user is None:
        raise HTTPException(status_code=404, detail="目标管理员不存在")
    assert auth.user is not None
    store_service.add_platform_admin(
        platform_id=platform_id,
        user_id=request.user_id,
        assigned_by=auth.user.user_id,
    )
    return ApiResponse(message="平台负责人已更新")


@router.delete("/{platform_id}/admins/{user_id}")
def remove_platform_admin(
    platform_id: int,
    user_id: int,
    auth: AuthContext = Depends(require_system_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    admins = store_service.list_platform_admins(platform_id)
    if not any(int(item["user_id"]) == user_id for item in admins):
        raise HTTPException(status_code=404, detail="目标负责人不存在")
    if len(admins) <= 1:
        raise HTTPException(status_code=409, detail="平台至少需要保留一个负责人")
    if platform["owner_user_id"] == user_id:
        raise HTTPException(status_code=409, detail="请先调整平台主负责人，再移除当前负责人")
    store_service.remove_platform_admin(platform_id=platform_id, user_id=user_id)
    return ApiResponse(message="平台负责人已移除")


@router.put("/{platform_id}/owner")
def update_platform_owner(
    platform_id: int,
    request: PlatformAdminAssignRequest,
    auth: AuthContext = Depends(require_system_admin),
) -> ApiResponse:
    _get_managed_platform(platform_id, auth)
    target_user = store_service.get_user_by_id(request.user_id)
    if target_user is None:
        raise HTTPException(status_code=404, detail="目标负责人不存在")
    store_service.update_platform_owner(platform_id=platform_id, owner_user_id=target_user.user_id)
    return ApiResponse(message="平台主负责人已更新")


@router.get("/{platform_id}/admins")
def list_platform_admins(platform_id: int, auth: AuthContext = Depends(require_admin)) -> ApiResponse:
    _get_managed_platform(platform_id, auth)
    items = [
        PlatformAdminRecord(
            user_id=int(item["user_id"]),
            full_name=str(item["full_name"]),
            email=item.get("email"),
            role=str(item["role"]),
            assigned_at=item.get("created_at"),
            is_primary=bool(item.get("is_primary")),
        ).model_dump(mode="json")
        for item in store_service.list_platform_admins(platform_id)
    ]
    return ApiResponse(message="平台负责人列表", data=items)


@router.get("")
def list_platforms(auth: AuthContext = Depends(require_admin)) -> ApiResponse:
    rows = store_service.list_platforms()
    owner_users = store_service.get_users_by_ids([int(row["owner_user_id"]) for row in rows])
    admins_by_platform = store_service.list_platform_admins_for_platforms([int(row["platform_id"]) for row in rows])
    manageable_ids = (
        set(store_service.list_managed_platform_ids(auth.user.user_id))
        if auth.role != "system_admin" and auth.user is not None
        else set()
    )
    items = []
    for row in rows:
        if auth.role != "system_admin" and int(row["platform_id"]) not in manageable_ids:
            continue
        owner = owner_users.get(int(row["owner_user_id"]))
        items.append(
            _serialize_platform_summary(
                row,
                owner_name=owner.full_name if owner else "未知负责人",
                admins=admins_by_platform.get(int(row["platform_id"]), []),
            )
        )
    return ApiResponse(message="平台列表", data=items)


@router.post("/registration-requests")
def create_platform_registration_request(
    request: PlatformRegistrationRequestCreateRequest,
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    assert auth.user is not None
    normalized_platform_key = request.platform_key.strip().lower()
    if normalized_platform_key == "standalone":
        raise HTTPException(status_code=409, detail='platform_key "standalone" 为系统内置保留平台')
    if store_service.get_platform_by_key(normalized_platform_key) is not None:
        raise HTTPException(status_code=409, detail=f'platform_key "{normalized_platform_key}" 已存在')
    try:
        row = store_service.create_platform_registration_request(
            applicant_user_id=auth.user.user_id,
            platform_key=normalized_platform_key,
            display_name=request.display_name.strip(),
            description=request.description.strip(),
            justification=request.justification.strip(),
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f'platform_key "{normalized_platform_key}" 已存在待处理申请') from exc
    return ApiResponse(
        message="平台注册申请已提交",
        data=PlatformRegistrationRequestSummary(**row).model_dump(mode="json"),
    )


@router.get("/registration-requests/mine")
def list_my_platform_registration_requests(auth: AuthContext = Depends(require_admin)) -> ApiResponse:
    assert auth.user is not None
    items = [
        PlatformRegistrationRequestSummary(**row).model_dump(mode="json")
        for row in store_service.list_platform_registration_requests(applicant_user_id=auth.user.user_id)
    ]
    return ApiResponse(message="我的平台注册申请", data=items)


@router.get("/registration-requests")
def list_platform_registration_requests(_auth: AuthContext = Depends(require_system_admin)) -> ApiResponse:
    items = [
        PlatformRegistrationRequestSummary(**row).model_dump(mode="json")
        for row in store_service.list_platform_registration_requests()
    ]
    return ApiResponse(message="平台注册申请列表", data=items)


@router.post("/registration-requests/{request_id}/approve")
def approve_platform_registration_request(
    request_id: int,
    request: PlatformRegistrationReviewRequest,
    auth: AuthContext = Depends(require_system_admin),
) -> ApiResponse:
    assert auth.user is not None
    target = store_service.get_platform_registration_request(request_id)
    if target is None:
        raise HTTPException(status_code=404, detail="申请不存在")
    if target["status"] != "pending":
        raise HTTPException(status_code=409, detail="仅待审批申请可以通过")
    if store_service.get_platform_by_key(target["platform_key"]) is not None:
        raise HTTPException(status_code=409, detail=f'platform_key "{target["platform_key"]}" 已存在')
    applicant = store_service.get_user_by_id(int(target["applicant_user_id"]))
    if applicant is None:
        raise HTTPException(status_code=404, detail="申请人不存在")
    try:
        platform = store_service.create_platform(
            platform_key=target["platform_key"],
            display_name=target["display_name"],
            host_type="embedded",
            description=target["description"],
            owner_user_id=applicant.user_id,
            assigned_by=auth.user.user_id,
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f'platform_key "{target["platform_key"]}" 已存在') from exc
    store_service.add_platform_admin(
        platform_id=platform["platform_id"],
        user_id=applicant.user_id,
        assigned_by=auth.user.user_id,
        is_primary=True,
    )
    reviewed = store_service.update_platform_registration_request_status(
        request_id=request_id,
        status="approved",
        reviewed_by=auth.user.user_id,
        review_comment=request.review_comment.strip(),
        approved_platform_id=platform["platform_id"],
    )
    assert reviewed is not None
    return ApiResponse(message="平台注册申请已通过", data=PlatformRegistrationRequestSummary(**reviewed).model_dump(mode="json"))


@router.post("/registration-requests/{request_id}/reject")
def reject_platform_registration_request(
    request_id: int,
    request: PlatformRegistrationReviewRequest,
    auth: AuthContext = Depends(require_system_admin),
) -> ApiResponse:
    assert auth.user is not None
    target = store_service.get_platform_registration_request(request_id)
    if target is None:
        raise HTTPException(status_code=404, detail="申请不存在")
    if target["status"] != "pending":
        raise HTTPException(status_code=409, detail="仅待审批申请可以驳回")
    reviewed = store_service.update_platform_registration_request_status(
        request_id=request_id,
        status="rejected",
        reviewed_by=auth.user.user_id,
        review_comment=request.review_comment.strip(),
    )
    assert reviewed is not None
    return ApiResponse(message="平台注册申请已驳回", data=PlatformRegistrationRequestSummary(**reviewed).model_dump(mode="json"))


@router.get("/{platform_id}")
def get_platform_detail(
    platform_id: int,
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    return ApiResponse(message="平台详情", data=_serialize_platform_summary(platform))


@router.get("/{platform_id}/integration-guide")
def get_platform_integration_guide(
    platform_id: int,
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    guide = platform_integration_service.build_guide(platform)
    return ApiResponse(message="平台接入教程", data=guide.model_dump(mode="json"))


@router.get("/{platform_id}/baseline")
def get_platform_baseline(
    platform_id: int,
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    summary = platform_baseline_service.list_summary(platform["platform_key"])
    return ApiResponse(message="平台基线环境", data=summary.model_dump(mode="json"))


@router.get("/{platform_id}/baseline/preset-skills")
def get_preset_skills(platform_id: int, auth: AuthContext = Depends(require_admin)) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    rows = market_skill_workspace.installations("platform", str(platform_id), include_paused=True)
    sizes = {}
    entries = []
    for row in rows:
        size = market_skill_workspace.package_size(row["package_id"])
        sizes[row["package_id"]] = size
        entries.append({key: row[key] for key in ("entry_id", "name", "version", "current_version", "status", "paused")}
                       | {"size": size})
    return ApiResponse(message="平台预置技能", data={
        "entries": entries, "total_size": sum(sizes.values()),
        "local_entries": [item.model_dump(mode="json") for item in platform_baseline_service.list_skills(platform["platform_key"])],
    })


@router.delete("/{platform_id}/baseline/preset-skills/{entry_id}")
def remove_preset_skill(platform_id: int, entry_id: str, auth: AuthContext = Depends(require_admin)) -> ApiResponse:
    _get_managed_platform(platform_id, auth)
    if not market_skill_workspace.remove("platform", str(platform_id), entry_id, actor=f"user:{auth.user.user_id}"):
        raise HTTPException(status_code=404, detail="平台预置技能不存在")
    return ApiResponse(message="已移除平台预置技能")


@router.get("/{platform_id}/baseline/files/content")
def get_platform_baseline_file_content(
    platform_id: int,
    relative_path: str = Query(...),
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        content = platform_baseline_service.read_text(platform["platform_key"], relative_path=relative_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ApiResponse(message="平台基线文件内容", data=content.model_dump(mode="json"))


@router.post("/{platform_id}/baseline/files/text")
def write_platform_baseline_file(
    platform_id: int,
    request: PlatformBaselineWriteRequest,
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        item = platform_baseline_service.write_text(platform["platform_key"], request)
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ApiResponse(message="平台基线文件已保存", data=item.model_dump(mode="json"))


@router.post("/{platform_id}/baseline/directories")
def create_platform_baseline_directory(
    platform_id: int,
    request: PlatformBaselineDirectoryRequest,
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        item = platform_baseline_service.create_directory(platform["platform_key"], request)
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ApiResponse(message="平台基线目录已创建", data=item.model_dump(mode="json"))


@router.patch("/{platform_id}/baseline/paths")
def move_platform_baseline_path(
    platform_id: int,
    request: PlatformBaselineMoveRequest,
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        item = platform_baseline_service.move_path(platform["platform_key"], request)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ApiResponse(message="平台基线路径已更新", data=item.model_dump(mode="json"))


@router.post("/{platform_id}/baseline/files")
async def upload_platform_baseline_file(
    platform_id: int,
    upload_file: UploadFile = File(...),
    target_relative_dir: str = Query(default="work"),
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        item = await platform_baseline_service.upload_file(
            platform["platform_key"],
            upload_file=upload_file,
            target_relative_dir=target_relative_dir,
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ApiResponse(message="平台基线文件上传成功", data=item.model_dump(mode="json"))


@router.post("/{platform_id}/baseline/files/import")
async def import_platform_baseline_file_tree(
    platform_id: int,
    upload_files: list[UploadFile] = File(...),
    relative_paths: list[str] = Form(...),
    target_relative_dir: str = Form(default="work"),
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        entries = await platform_baseline_service.upload_file_tree(
            platform["platform_key"],
            uploads=upload_files,
            relative_paths=relative_paths,
            target_relative_dir=target_relative_dir,
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    payload = PlatformBaselineBulkImportResult(imported_count=len(entries), entries=entries)
    return ApiResponse(message="平台基线文件夹导入成功", data=payload.model_dump(mode="json"))


@router.delete("/{platform_id}/baseline/files")
def delete_platform_baseline_file(
    platform_id: int,
    relative_path: str = Query(...),
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        platform_baseline_service.delete_file(platform["platform_key"], relative_path=relative_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ApiResponse(message="平台基线文件已删除")


@router.get("/{platform_id}/baseline/files/download")
def download_platform_baseline_file(
    platform_id: int,
    relative_path: str = Query(...),
    auth: AuthContext = Depends(require_admin),
) -> FileResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        path = platform_baseline_service.resolve_file(platform["platform_key"], relative_path=relative_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path=path, filename=path.name)


@router.post("/{platform_id}/baseline/skills")
async def upload_platform_baseline_skill(
    platform_id: int,
    skill_file: UploadFile = File(...),
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        items = await platform_baseline_service.upload_skill(platform["platform_key"], upload_file=skill_file)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ApiResponse(
        message="平台基线技能上传成功",
        data={"items": [item.model_dump(mode="json") for item in items]},
    )


@router.delete("/{platform_id}/baseline/skills/{skill_name:path}")
def delete_platform_baseline_skill(
    platform_id: int,
    skill_name: str,
    auth: AuthContext = Depends(require_admin),
) -> ApiResponse:
    platform = _get_managed_platform(platform_id, auth)
    try:
        platform_baseline_service.delete_skill(platform["platform_key"], skill_name=skill_name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ApiResponse(message="平台基线技能已删除")


@router.post("/embed/bootstrap", response_model=EmbedBootstrapResponse)
def bootstrap_embed(
    request: EmbedBootstrapRequest,
    platform: dict = Depends(require_platform_secret),
) -> EmbedBootstrapResponse:
    if platform["platform_key"] != request.platform_key:
        raise HTTPException(status_code=403, detail="平台密钥与目标平台不匹配")
    session, embed_token = conversation_service.bootstrap_host_workbench(
        platform_key=request.platform_key,
        external_user_id=request.external_user_id,
        external_user_name=request.external_user_name,
        external_org_id=request.external_org_id,
        conversation_id=request.conversation_id,
        conversation_key=request.conversation_key,
        host_name=request.host_name,
    )
    return EmbedBootstrapResponse(
        conversation_id=session.conversation_id or "",
        session_id=session.session_id,
        embed_token=embed_token,
        host_name=session.host_name,
    )
