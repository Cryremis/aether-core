-- 目录热更新与消息检查点有各自的并发版本。未更新过的旧会话仍从原快照读取。
CREATE TABLE session_tool_catalogs (
    session_id TEXT PRIMARY KEY REFERENCES context_snapshots(session_id) ON DELETE CASCADE,
    revision BIGINT NOT NULL,
    payload TEXT NOT NULL
);
