-- 只在真正入队时扣费。幂等重放、会话冲突、事务回滚均不消耗令牌。
CREATE TABLE runtime_rollout (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0,
    max_inflight integer NOT NULL DEFAULT 0 CHECK (max_inflight >= 0),
    per_second integer NOT NULL DEFAULT 0 CHECK (per_second >= 0),
    allowed text[] NOT NULL DEFAULT '{}',
    tokens double precision NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO runtime_rollout DEFAULT VALUES;
CREATE TABLE runtime_rollout_history (
    revision bigint PRIMARY KEY, changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    max_inflight integer NOT NULL, per_second integer NOT NULL, allowed text[] NOT NULL,
    reason text NOT NULL
);

CREATE FUNCTION check_rollout() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    policy runtime_rollout%ROWTYPE;
    stamp timestamptz;
    available double precision;
BEGIN
    -- admit_run 已持有全局准入锁，控制面变更也遵循同一加锁顺序。
    SELECT * INTO STRICT policy FROM runtime_rollout WHERE singleton FOR UPDATE;
    IF policy.max_inflight=0 OR NOT (NEW.tenant=ANY(policy.allowed))
       OR EXISTS (SELECT FROM run_dispatch OFFSET greatest(0,policy.max_inflight-1) LIMIT 1) THEN
        RAISE EXCEPTION 'rollout capacity' USING ERRCODE='AC429';
    END IF;
    stamp := clock_timestamp();
    available := least(policy.per_second, policy.tokens +
        greatest(0,extract(epoch FROM stamp-policy.updated_at))*policy.per_second);
    IF available < 1 THEN
        RAISE EXCEPTION 'rollout rate' USING ERRCODE='AC429';
    END IF;
    UPDATE runtime_rollout SET tokens=available-1, updated_at=greatest(stamp,updated_at) WHERE singleton;
    RETURN NEW;
END $$;
CREATE TRIGGER enforce_rollout BEFORE INSERT ON run_dispatch
    FOR EACH ROW EXECUTE FUNCTION check_rollout();

-- 包括接管失败和队列超时在内的持久化终态，不依赖已离线进程的计数器。
CREATE INDEX runtime_recent_outcomes ON agent_runs(finished_at) INCLUDE(status)
    WHERE finished_at IS NOT NULL;
