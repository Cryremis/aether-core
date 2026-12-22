-- 对已部署的 v1 增量升级。调度策略独立于业务实体，不需要预置所有租户。
CREATE TABLE runtime_tenants (
    tenant text PRIMARY KEY,
    weight integer NOT NULL DEFAULT 1 CHECK (weight BETWEEN 1 AND 100),
    max_active integer NOT NULL DEFAULT 0 CHECK (max_active >= 0),
    max_queued integer NOT NULL DEFAULT 0 CHECK (max_queued >= 0),
    daily_tokens bigint NOT NULL DEFAULT 0 CHECK (daily_tokens >= 0),
    virtual_finish numeric NOT NULL DEFAULT 0
);
INSERT INTO runtime_tenants(tenant) SELECT DISTINCT tenant FROM run_dispatch;
-- 休眠租户不能积攒无限优先权。每批只由持有领取锁的事务推进一次时钟。
CREATE TABLE runtime_fair_clock (singleton boolean PRIMARY KEY CHECK(singleton), floor_value numeric NOT NULL);
INSERT INTO runtime_fair_clock VALUES(true,0);
CREATE INDEX dispatch_backlog ON run_dispatch(tenant,queued_at) WHERE state IN ('admitting','queued','leased');
CREATE INDEX dispatch_due ON run_dispatch(deadline) WHERE state IN ('queued','admitting','leased');
ALTER TABLE run_dispatch ADD COLUMN retries integer NOT NULL DEFAULT 0;
ALTER TABLE run_dispatch ADD COLUMN claimed_at timestamptz;
ALTER TABLE run_dispatch ADD COLUMN ready_at timestamptz;

CREATE TABLE tenant_usage (
    tenant text NOT NULL, day date NOT NULL, tokens bigint NOT NULL CHECK (tokens >= 0),
    PRIMARY KEY(tenant,day)
);
ALTER TABLE model_reservations ADD COLUMN tenant text;
ALTER TABLE model_reservations ADD COLUMN settled boolean NOT NULL DEFAULT false;

-- 限额核对和两级预留在同一个短事务完成。租户从有效的执行租约读取，不能由调用方指定。
CREATE FUNCTION reserve_model(reservation text, upstream text, estimate bigint, lifetime integer,
    slots integer, rpm integer, tpm bigint, rid text, worker_id text, generation bigint)
RETURNS text LANGUAGE plpgsql AS $$
DECLARE
    account text;
    stamp timestamptz;
    cap bigint;
    active bigint;
    requests bigint;
    budget numeric;
BEGIN
    IF rid IS NOT NULL THEN
        SELECT tenant INTO account FROM run_dispatch WHERE run_id=rid AND owner=worker_id
            AND epoch=generation AND state='executing' AND expires_at>clock_timestamp() FOR SHARE;
        IF NOT FOUND THEN RETURN 'lost'; END IF;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('model:'||upstream,0));
    stamp := clock_timestamp();
    SELECT count(*) FILTER (WHERE expires_at>stamp),
           count(*) FILTER (WHERE started_at>stamp-interval '1 minute'),
           coalesce(sum(tokens) FILTER (WHERE started_at>stamp-interval '1 minute'),0)
      INTO active, requests, budget
      FROM model_reservations WHERE provider=upstream
        AND (expires_at>stamp OR ((rpm>0 OR tpm>0) AND started_at>stamp-interval '1 minute'));
    IF active>=slots OR (rpm>0 AND requests>=rpm) OR (tpm>0 AND budget+estimate>tpm) THEN
        RETURN 'full';
    END IF;
    IF account IS NOT NULL THEN
        SELECT daily_tokens INTO STRICT cap FROM runtime_tenants WHERE tenant=account FOR SHARE;
        IF cap>0 AND estimate>cap THEN RETURN 'budget'; END IF;
        INSERT INTO tenant_usage AS u(tenant,day,tokens)
        VALUES(account,(stamp AT TIME ZONE 'UTC')::date,estimate)
        ON CONFLICT (tenant,day) DO UPDATE SET tokens=u.tokens+excluded.tokens
        WHERE cap=0 OR u.tokens+excluded.tokens<=cap;
        IF NOT FOUND THEN RETURN 'budget'; END IF;
    END IF;
    INSERT INTO model_reservations(id,provider,tokens,started_at,expires_at,tenant)
    VALUES(reservation,upstream,estimate,stamp,stamp+lifetime*interval '1 second',account);
    RETURN 'accepted';
END $$;

CREATE TABLE run_recovery (
    run_id text PRIMARY KEY REFERENCES agent_runs ON DELETE CASCADE,
    reason text NOT NULL, epoch bigint NOT NULL, checkpoint jsonb,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at timestamptz, resolution text
);
CREATE INDEX open_recovery ON run_recovery(recorded_at) WHERE resolved_at IS NULL;

-- 正常失败、取消和调度回收走同一条终态路径，未知工具结果必须先核对。
CREATE FUNCTION guard_unknown_effect() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM context_tool_executions WHERE session_id=NEW.session_id
               AND run_id=NEW.run_id AND status='executing') THEN
        INSERT INTO run_recovery(run_id,reason,epoch,checkpoint)
        SELECT run_id,'tool_outcome_unknown',epoch,checkpoint FROM run_dispatch WHERE run_id=NEW.run_id
        ON CONFLICT(run_id) DO NOTHING;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_unknown_effect BEFORE UPDATE OF status ON agent_runs
    FOR EACH ROW WHEN (NEW.status NOT IN ('queued','running')) EXECUTE FUNCTION guard_unknown_effect();

-- 在同一条服务端语句中完成去重、容量检查和提交。锁只保护数据库内的短临界区。
CREATE FUNCTION admit_run(
    rid text, sid text, cid text, wid text, account text, parent_id text, kind text,
    request_body text, idem text, created text, args jsonb, queue_limit integer, tenant_limit integer,
    ttl integer, resume_after integer, rev bigint
) RETURNS TABLE(outcome text, admitted_id text) LANGUAGE plpgsql AS $$
DECLARE
    previous agent_runs%ROWTYPE;
    account_limit integer;
BEGIN
    -- 所有入口按同一顺序加锁，防止批次内后续会话与单条准入形成锁环。
    PERFORM pg_advisory_xact_lock(hashtextextended('run-admission',0));
    IF rev IS NOT NULL THEN
        UPDATE workspace_members SET last_active_at=created WHERE session_id=sid AND workspace_id=wid;
        IF NOT FOUND THEN RETURN QUERY SELECT 'stale',rid; RETURN; END IF;
        PERFORM 1 FROM context_snapshots WHERE session_id=sid AND revision=rev FOR SHARE;
        IF NOT FOUND THEN RETURN QUERY SELECT 'stale',rid; RETURN; END IF;
        IF cid IS NOT NULL THEN
            PERFORM 1 FROM conversations WHERE conversation_id=cid AND session_id=sid AND deleted_at IS NULL
                AND (workspace_id IS NULL OR workspace_id=wid)
                AND (CASE WHEN platform_id IS NOT NULL THEN 'platform:'||platform_id
                          ELSE 'user:'||coalesce(owner_user_id::text,'None') END)=account FOR UPDATE;
            IF NOT FOUND THEN RETURN QUERY SELECT 'stale',rid; RETURN; END IF;
        ELSIF EXISTS (SELECT FROM conversations WHERE session_id=sid) THEN
            RETURN QUERY SELECT 'stale',rid; RETURN;
        END IF;
    END IF;

    INSERT INTO runtime_tenants(tenant) VALUES(account) ON CONFLICT DO NOTHING;
    -- 先处理会话竞争。未获准的新增记录由调用方以异常回滚或在下方撤销。
    IF resume_after IS NULL THEN
        INSERT INTO agent_runs(run_id,session_id,conversation_id,parent_run_id,root_run_id,agent_kind,
            status,request_json,idempotency_key,trace_id,created_at)
        VALUES(rid,sid,cid,parent_id,coalesce(parent_id,rid),kind,'queued',request_body,idem,rid,created)
        ON CONFLICT DO NOTHING;
        IF NOT FOUND THEN
            IF idem IS NOT NULL AND cid IS NOT NULL THEN
                SELECT * INTO previous FROM agent_runs WHERE conversation_id=cid AND session_id=sid
                    AND idempotency_key=idem;
                IF FOUND AND previous.request_json::jsonb=request_body::jsonb THEN
                    RETURN QUERY SELECT 'replay',previous.run_id; RETURN;
                END IF;
            END IF;
            RETURN QUERY SELECT 'busy',rid; RETURN;
        END IF;
    ELSE
        UPDATE agent_runs a SET status='queued'
        WHERE a.run_id=rid AND a.session_id=sid AND a.status='waiting_input'
          AND coalesce((SELECT created_at FROM run_events WHERE run_id=rid AND seq=a.event_cursor),
                       a.created_at)::timestamptz > clock_timestamp()-resume_after*interval '1 second';
        IF NOT FOUND THEN RETURN QUERY SELECT 'closed',rid; RETURN; END IF;
    END IF;

    -- 唯一约束竞争结束后再查隔离状态，避免与终态事务并发时漏掉新产生的未知回执。
    IF EXISTS (SELECT FROM run_recovery r JOIN agent_runs a USING(run_id)
               WHERE a.session_id=sid AND r.resolved_at IS NULL) THEN
        RAISE EXCEPTION 'unresolved tool outcome' USING ERRCODE='AC409';
    END IF;
    SELECT coalesce(nullif(max_queued,0),tenant_limit) INTO account_limit FROM runtime_tenants WHERE tenant=account;
    IF kind='subagent' AND EXISTS (
        SELECT FROM runtime_tenants t WHERE t.tenant=account AND t.max_active>0
          AND t.max_active<=(SELECT count(*) FROM run_dispatch WHERE tenant=account AND state IN ('leased','executing'))
    ) THEN
        RAISE EXCEPTION 'no child capacity' USING ERRCODE='AC429';
    END IF;
    IF (queue_limit IS NOT NULL AND EXISTS (
            SELECT FROM run_dispatch WHERE state IN ('admitting','queued','leased')
            OFFSET greatest(queue_limit-1,0) LIMIT 1))
       OR EXISTS (SELECT FROM run_dispatch WHERE tenant=account AND state IN ('admitting','queued','leased')
                  OFFSET (account_limit-1) LIMIT 1) THEN
        RAISE EXCEPTION 'queue full' USING ERRCODE='AC429';
    END IF;
    IF NOT EXISTS (SELECT FROM run_dispatch WHERE tenant=account AND state IN ('queued','admitting')) THEN
        UPDATE runtime_tenants SET virtual_finish=f.floor_value FROM runtime_fair_clock f
        WHERE tenant=account AND virtual_finish<f.floor_value;
    END IF;
    INSERT INTO run_dispatch(run_id,tenant,workspace_id,input,state,deadline,checkpoint,ready_at)
    VALUES(rid,account,wid,args,CASE WHEN rev IS NULL THEN 'admitting' ELSE 'queued' END,
           clock_timestamp()+ttl*interval '1 second',
           CASE WHEN rev IS NOT NULL THEN jsonb_build_object('version',1,'ledger_revision',rev,'boundary','before_engine') END,
           CASE WHEN rev IS NOT NULL THEN clock_timestamp() END);
    IF rev IS NOT NULL AND cid IS NOT NULL THEN
        UPDATE conversations SET last_run_id=rid WHERE conversation_id=cid;
    END IF;
    RETURN QUERY SELECT 'accepted',rid;
END $$;

-- 仅处理无回调且已有快照的普通提交。子事务隔离业务拒绝，系统错误回滚整批。
CREATE FUNCTION admit_snapshots(items jsonb, queue_limit integer, tenant_limit integer, ttl integer)
RETURNS TABLE(request_id text, outcome text, admitted_id text) LANGUAGE plpgsql AS $$
DECLARE
    item record;
    remaining_limit integer := queue_limit;
BEGIN
    IF jsonb_array_length(items)>64 THEN RAISE EXCEPTION 'admission batch too large'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('run-admission',0));
    -- 在同一把准入锁下确认整批都有容量。临近上限时仍逐条检查，不能多放一个请求。
    IF jsonb_array_length(items)<=queue_limit AND NOT EXISTS (
        SELECT FROM run_dispatch WHERE state IN ('admitting','queued','leased')
        OFFSET greatest(queue_limit-jsonb_array_length(items),0) LIMIT 1
    ) THEN
        remaining_limit := NULL;
    END IF;
    FOR item IN SELECT * FROM jsonb_to_recordset(items) AS x(
        rid text, sid text, cid text, wid text, account text, body text, args jsonb, created text, rev bigint
    ) LOOP
        BEGIN
            RETURN QUERY SELECT item.rid,r.outcome,r.admitted_id FROM admit_run(
                item.rid,item.sid,item.cid,item.wid,item.account,NULL,'main',item.body,NULL,
                item.created,item.args,remaining_limit,tenant_limit,ttl,NULL,item.rev) r;
        EXCEPTION
            WHEN SQLSTATE 'AC429' THEN RETURN QUERY SELECT item.rid,'full',item.rid;
            WHEN SQLSTATE 'AC409' THEN RETURN QUERY SELECT item.rid,'held',item.rid;
        END;
    END LOOP;
END $$;

-- 以每个租户的虚拟完成时间加上候选任务的加权成本排序。租户内 FIFO，给子任务保留进度。
CREATE FUNCTION claim_runs(worker_id text,node text,children_only boolean,batch integer,ttl integer)
RETURNS TABLE(job_id text, job_input jsonb, workspace text, sid text, snapshot jsonb, version bigint, account text)
LANGUAGE plpgsql AS $$
BEGIN
    -- 只有一次 SQL 往返，任务领取结束前不运行任何业务代码。竞争者短暂等待下一批。
    IF NOT EXISTS (SELECT FROM run_dispatch WHERE state='queued') THEN RETURN; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('run-claims',0));
    RETURN QUERY
    WITH active AS (
        SELECT d.tenant,count(*) AS used FROM run_dispatch d JOIN runtime_tenants t USING(tenant)
        WHERE d.state IN ('leased','executing') AND t.max_active>0 GROUP BY d.tenant
    ), ranked AS (
        SELECT d.run_id,d.tenant,d.queued_at,t.weight,t.virtual_finish,t.max_active,
               coalesce(b.used,0) AS used,
               row_number() OVER (PARTITION BY d.tenant ORDER BY (a.agent_kind='subagent') DESC,
                                  d.queued_at,d.run_id) AS pos
        FROM run_dispatch d JOIN runtime_tenants t USING(tenant)
        JOIN agent_runs a ON a.run_id=d.run_id
        LEFT JOIN active b ON b.tenant=d.tenant
        LEFT JOIN workspace_nodes n ON n.workspace_id=d.workspace_id
        WHERE d.state='queued' AND d.cancel_at IS NULL AND d.deadline>statement_timestamp()
          AND (n.node_id IS NULL OR n.node_id=node) AND (NOT children_only OR a.agent_kind='subagent')
    ), picked AS MATERIALIZED (
        SELECT d.run_id,d.workspace_id FROM ranked r JOIN run_dispatch d ON d.run_id=r.run_id
        WHERE (r.max_active=0 OR r.pos+r.used<=r.max_active)
          AND d.state='queued' AND d.cancel_at IS NULL AND d.deadline>clock_timestamp()
        ORDER BY r.virtual_finish + r.pos::numeric/r.weight, r.queued_at, r.run_id
        LIMIT batch FOR UPDATE OF d SKIP LOCKED
    ), bound AS (
        INSERT INTO workspace_nodes(workspace_id,node_id)
        SELECT DISTINCT p.workspace_id,node FROM picked p ORDER BY p.workspace_id
        ON CONFLICT(workspace_id) DO UPDATE SET touched_at=clock_timestamp()
            WHERE workspace_nodes.node_id=node
        RETURNING workspace_id
    ), taken AS (
        UPDATE run_dispatch d SET owner=worker_id,epoch=nextval('run_lease_epoch'),state='leased',
            expires_at=clock_timestamp()+ttl*interval '1 second',claimed_at=clock_timestamp()
        FROM picked p JOIN bound b USING(workspace_id) WHERE d.run_id=p.run_id
        RETURNING d.*
    ), charged AS (
        UPDATE runtime_tenants t SET virtual_finish=t.virtual_finish+c.cost::numeric/t.weight
        FROM (SELECT tenant,count(*) AS cost FROM taken GROUP BY tenant) c WHERE t.tenant=c.tenant
        RETURNING t.virtual_finish
    ), advance AS (
        UPDATE runtime_fair_clock SET floor_value=(SELECT min(virtual_finish) FROM charged)
        WHERE floor_value<(SELECT min(virtual_finish) FROM charged)
    )
    SELECT d.run_id,d.input,d.workspace_id,a.session_id,d.checkpoint,d.epoch,d.tenant
    FROM taken d JOIN agent_runs a USING(run_id) ORDER BY d.queued_at,d.run_id;
END $$;
