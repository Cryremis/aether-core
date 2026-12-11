import pytest

from app.services.context.inference_telemetry import AttemptTiming, compare_prefix, normalized_usage, request_prefix


def test_compare_actual_request_prefix_distinguishes_append_and_mismatch():
    system = {"role": "system", "content": "rules"}
    user = {"role": "user", "content": "original"}
    response = {"role": "assistant", "content": "result"}
    baseline = request_prefix({"messages": [system, user], "tools": [{"name": "read"}]}, "v1")
    appended = request_prefix({"messages": [system, user, response], "tools": [{"name": "read"}]}, "v1")
    changed = request_prefix({"messages": [system, {**user, "content": "edited"}], "tools": [{"name": "read"}]}, "v1")
    assert compare_prefix(baseline, appended)["divergence_reason"] == "clean_append"
    assert compare_prefix(baseline, changed)["prefix_diverged_at_index"] == 1
    assert compare_prefix(baseline, {**changed, "system_hash": "new"})["divergence_reason"] == "system_prompt_changed"
    assert compare_prefix(baseline, {**changed, "tool_schema_hash": "new"})["divergence_reason"] == "tools_changed"


def test_timing_and_provider_usage():
    timing = AttemptTiming(start=9.9, request_started=10, request_finished=10.4, db_overhead_ms=20)
    timing.observe({"choices": [{"delta": {"reasoning_content": "think"}}]}, 10.1)
    timing.observe({"choices": [{"delta": {"tool_calls": [{"index": 0}]}}]}, 10.2)
    timing.observe({"usage": {"prompt_tokens": 10, "completion_tokens": 3,
                              "prompt_tokens_details": {"cached_tokens": 8},
                              "completion_tokens_details": {"reasoning_tokens": 1}}}, 10.3)
    metrics = timing.metrics()
    assert metrics["ttft_ms"] == 100
    assert metrics["ttft_content_ms"] == 200
    assert metrics["tpot_ms"] == 50
    assert metrics["llm_e2e_ms"] == 400
    assert metrics["queue_db_overhead_ms"] == 120
    assert metrics["cache_hit_rate"] == pytest.approx(0.8)
    assert normalized_usage({"input_tokens": 2, "cache_read_input_tokens": 6,
                             "cache_creation_input_tokens": 2})["prompt_tokens"] == 10


def test_legacy_attempt_rows_survive_telemetry_migration(tmp_path):
    import sqlite3

    from app.services.context.history_store import history_store
    from app.services.store import store_service
    from test_agent_engine import initialize_store

    database = tmp_path / "storage" / "aethercore-test.db"
    database.parent.mkdir()
    with sqlite3.connect(database) as conn:
        conn.execute("""
            CREATE TABLE context_attempts (session_id TEXT, attempt_id TEXT, manifest TEXT, response TEXT,
                status TEXT, PRIMARY KEY(session_id,attempt_id))
        """)
        conn.execute("INSERT INTO context_attempts VALUES(?,?,?,?,?)", ("legacy", "old", "{}", "{}", "completed"))
    initialize_store(tmp_path)
    assert history_store.diagnostics("legacy")["items"][0]["attempt_id"] == "old"
    assert not history_store.inference_attempts("legacy")["items"]
    fingerprint = request_prefix({"messages": [{"role": "system", "content": "stable"}]}, "test")
    history_store.start_attempt("legacy", "new", {"run_id": "run-1", "trace_id": "run-1", "turn_index": 1}, prefix=fingerprint)
    history_store.update_attempt_telemetry("legacy", "new", {"ttft_ms": 15, "prompt_tokens": 4, "cached_tokens": 3})
    assert history_store.inference_attempts("legacy")["items"][0]["telemetry"]["trace_id"] == "run-1"
    assert history_store.inference_summary("legacy")[0]["cached"] == 3
    store_service.close_thread_connection()
