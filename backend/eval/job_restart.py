"""Isolated process-boundary check. Invoke explicitly via pytest -n0 eval/job_restart.py."""
import json
import os
import subprocess
import sys


def test_submitter_exits_before_job_completes(tmp_path):
    environment = dict(os.environ, STORAGE_ROOT=str(tmp_path), SANDBOX_EXECUTOR="local",
                       SANDBOX_LOCAL_ENABLED="true", RUNTIME_ROLE="standalone",
                       METADATA_DB_NAME="recovery-test.db")
    submit = """
import asyncio, json, sys
from app.services.store import store_service
from app.services.session_service import session_service
from app.services.shell_jobs import shell_jobs
store_service.initialize()
s = session_service.get_or_create()
windows = sys.platform == 'win32'
r = asyncio.run(shell_jobs.handle(s, {
    "command": "Start-Sleep -Seconds 2; echo completed" if windows else "sleep 2 && echo completed",
    "shell": "powershell" if windows else "bash", "yield_time_ms": 0}))
print(json.dumps([s.session_id, s.workspace_id, r.data["job_id"]]))
"""
    response = subprocess.check_output([sys.executable, "-c", submit], env=environment, timeout=30)
    session, workspace, key = json.loads(response.splitlines()[-1])
    resume = """
import asyncio, json, sys
from app.services.shell_jobs import shell_jobs
from app.services.session_types import AgentSession
s = AgentSession(session_id=sys.argv[1], workspace_id=sys.argv[2])
listing = asyncio.run(shell_jobs.handle(s, {"list_jobs": True}))
assert listing.data["jobs"][0]["job_id"] == sys.argv[3]
r = asyncio.run(shell_jobs.handle(s, {"job_id": sys.argv[3], "yield_time_ms": 20000, "cursor": 65536}))
assert r.data["exit_code"] == 0 and "completed" in r.data["stdout"]
print("recovered completion after submitter exited")
"""
    subprocess.run([sys.executable, "-c", resume, session, workspace, key],
                   check=True, env=environment, timeout=35)
