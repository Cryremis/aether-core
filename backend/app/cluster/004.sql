CREATE TABLE IF NOT EXISTS tool_resource_leases (
    scope TEXT NOT NULL, resource TEXT NOT NULL, holder TEXT NOT NULL,
    exclusive INTEGER NOT NULL, expires BIGINT NOT NULL,
    PRIMARY KEY(scope,holder));
CREATE TABLE shell_jobs (
    job_id TEXT PRIMARY KEY, owner TEXT NOT NULL, workspace TEXT NOT NULL, node TEXT NOT NULL,
    state TEXT NOT NULL, heartbeat BIGINT NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
    cursor_pos BIGINT NOT NULL DEFAULT 0, tail TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT ''
);
CREATE INDEX shell_jobs_owner ON shell_jobs(owner,state);
CREATE INDEX shell_jobs_expiry ON shell_jobs(heartbeat);
