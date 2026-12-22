# backend/app/main.py
import faulthandler

from app.api.routes.auth import router as auth_router
from app.api.routes.memory import router as memory_router
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from app.services.session_identity import SessionIdentityConflict
from fastapi.middleware.cors import CORSMiddleware
from app.api.lifecycle import AdmissionMiddleware, router as lifecycle_router
from app.services.lifecycle_service import lifecycle_service
from app.services.runtime_guard import standalone_lock, validate_cluster
from app.services.runtime_metrics import metrics

from app.api.routes.agent import router as agent_router
from app.api.routes.admin_audit import router as admin_audit_router
from app.api.routes.admin_ips import router as admin_ips_router
from app.api.routes.admin_conversations import router as admin_conversations_router
from app.api.routes.files import router as files_router
from app.api.routes.health import router as health_router
from app.api.routes.host import router as host_router
from app.api.routes.llm import router as llm_router
from app.api.routes.platforms import router as platforms_router
from app.api.routes.platform_runtime_images import router as platform_runtime_images_router
from app.api.routes.platform_sandbox_proxy import router as platform_sandbox_proxy_router
from app.api.routes.prompts import router as prompts_router
from app.api.routes.runtimes import router as runtimes_router
from app.api.routes.schedules import router as schedules_router
from app.api.routes.sessions import router as sessions_router
from app.api.routes.skills import router as skills_router
from app.api.routes.capabilities import router as capabilities_router
from app.api.routes.extensions import router as extensions_router
from app.core.config import settings
from app.core.logging import configure_logging
from app.services.workspace_runtime_service import workspace_runtime_service
from app.services.agent_run_service import agent_run_service
from app.services.cross_chat_service import cross_chat_service
from app.services.llm_client import llm_client
from app.services.skill_service import skill_service
from app.services.scheduling.scheduler import schedule_scheduler
from app.services.store import store_service

faulthandler.enable()
configure_logging()
if settings.runtime_role not in {"standalone", "api"}:
    raise RuntimeError("Run cluster workers and scheduler with python -m app.cluster")
if settings.clustered:
    validate_cluster()
else:
    # 文件描述符随进程退出自动释放。必须在 initialize 的中断恢复之前获得。
    _database_owner = standalone_lock(store_service._db_path)
skill_service.ensure_built_in_layout()
store_service.initialize()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with llm_client.lifespan(), metrics.monitor_loop():
        if settings.clustered:
            from app.cluster.database import close_pools
            from app.cluster.streams import streams

            lifecycle_service.start()
            try:
                yield
            finally:
                lifecycle_service.stop()
                await streams.close()
                close_pools()
            return
        await agent_run_service.start_background_tasks()
        await workspace_runtime_service.start_background_tasks()
        if settings.scheduler_enabled:
            await schedule_scheduler.start()
        lifecycle_service.start()
        await cross_chat_service.start()
        try:
            yield
        finally:
            await cross_chat_service.stop()
            lifecycle_service.stop()
            if settings.scheduler_enabled:
                await schedule_scheduler.stop()
            await agent_run_service.stop_background_tasks()
            await workspace_runtime_service.stop_background_tasks()


app = FastAPI(title=settings.app_name, debug=settings.app_debug, lifespan=lifespan)
app.add_middleware(AdmissionMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(SessionIdentityConflict)
async def session_identity_conflict(_request: Request, exc: SessionIdentityConflict):
    # 不回显其他平台或用户的身份；冲突原值留在存储中供管理员核对。
    return JSONResponse(status_code=409, content={"detail": str(exc)})


app.include_router(health_router)
app.include_router(lifecycle_router)
app.include_router(auth_router)
app.include_router(memory_router)
app.include_router(admin_audit_router)
app.include_router(admin_ips_router)
app.include_router(admin_conversations_router)
app.include_router(llm_router)
app.include_router(prompts_router)
app.include_router(platforms_router)
app.include_router(platform_runtime_images_router)
app.include_router(platform_sandbox_proxy_router)
app.include_router(runtimes_router)
app.include_router(host_router)
app.include_router(agent_router)
app.include_router(files_router)
app.include_router(skills_router)
app.include_router(capabilities_router)
app.include_router(extensions_router)
app.include_router(sessions_router)
app.include_router(schedules_router)


@app.get("/")
def root() -> dict[str, str]:
    """服务入口。"""

    return {"name": settings.app_name, "status": "ok"}
