"""DB・外部APIが使えない環境でも設定から固定応答へ切り替えられることを確認。"""

import asyncio
import json
import logging
import subprocess
import sys
from dataclasses import replace
from datetime import datetime

import httpx
import pytest
import yaml

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from file_scan.config import ConfigError
from search import api, cli, config, models

AUTH = {"Authorization": "Bearer test-mode-key"}
CONTENT = "これは検索APIのテスト応答です。DB検索は実行していません。"


def request_body(query="テスト質問"):
    return {
        "knowledge_id": "test",
        "query": query,
        "retrieval_setting": {"top_k": 1, "score_threshold": 1.0},
    }


@pytest.fixture
def test_config(tmp_path, monkeypatch):
    path = tmp_path / "search.yaml"
    path.write_text("search:\n  test_mode: true\n", encoding="utf-8")
    monkeypatch.setenv("FILE_SCAN_SEARCH_API_KEY", "test-mode-key")
    monkeypatch.setattr(models, "count_tokens", forbidden)
    return path


def forbidden(*args, **kwargs):
    pytest.fail("テストモードでDB・検索サービス・取込設定を使用しました")


@pytest.mark.parametrize("route", ["/search-with-status", "/retrieval"])
def test_debug_log_full_request_and_wire_response(test_config, route, caplog):
    test_config.write_text("search:\n  test_mode: true\n  debug_log: true\n")
    caplog.set_level(logging.DEBUG, logger="search.debug")
    payload = request_body("機密の質問\n次の行")
    with TestClient(api.create_app(config.load_search_settings(test_config))) as client:
        response = client.post(route, json=payload, headers=AUTH)
        denied = client.post(route, json=request_body("unauthorized-secret"), headers={})
        invalid = client.post(route, json=payload | {"password": "invalid-secret"}, headers=AUTH)
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "search.debug"]
    for reply in (response, denied, invalid):
        matches = [e for e in events if e["request_id"] == reply.headers["x-request-id"]]
        assert matches
        assert matches[0]["event"] == "received" and matches[0]["path"] == route
        assert matches[-1]["status"] == reply.status_code and matches[-1]["body"] == reply.json()
    assert [e["body"] for e in events if e["event"] == "request"] == [payload]
    assert all(e["event"] != "sql" for e in events)
    logged = json.dumps(events)
    assert all(secret not in logged for secret in ("test-mode-key", "unauthorized-secret", "invalid-secret"))


def test_default_disables_debug_even_with_debug_logger(test_config, caplog):
    caplog.set_level(logging.DEBUG, logger="search.debug")
    settings = config.load_search_settings(test_config)
    assert settings.debug_log is False
    with TestClient(api.create_app(settings)) as client:
        assert client.post("/retrieval", json=request_body(), headers=AUTH).is_success
    assert not any(r.name == "search.debug" for r in caplog.records)


@pytest.mark.parametrize("value", ["'false'", "1", "null", "[]"])
def test_debug_log_requires_boolean(test_config, value):
    test_config.write_text(f"search:\n  test_mode: true\n  debug_log: {value}\n")
    with pytest.raises(ConfigError, match="search.debug_log"):
        config.load_search_settings(test_config)


def test_large_debug_event_preserves_text_and_redacts_configured_key(test_config, caplog):
    test_config.write_text("search:\n  test_mode: true\n  debug_log: true\n")
    caplog.set_level(logging.DEBUG, logger="search.debug")
    payload = request_body("あ" * 3900 + "\n" + "test-mode-key")
    with TestClient(api.create_app(config.load_search_settings(test_config))) as client:
        reply = client.post("/retrieval", json=payload, headers=AUTH)
    parts = [json.loads(r.getMessage()) for r in caplog.records if r.name == "search.debug"]
    parts = [p for p in parts if p["event"] == "request"]
    assert len(parts) > 1 and {p["request_id"] for p in parts} == {reply.headers["x-request-id"]}
    assert [p["part"] for p in parts] == list(range(1, 1 + parts[0]["parts"]))
    assert {p["seq"] for p in parts} == {parts[0]["seq"]}
    data = json.loads("".join(p["fragment"] for p in parts))
    assert data["body"]["query"] == "あ" * 3900 + "\n[REDACTED]"


def test_switching_to_test_mode_masks_service_environment(test_config, monkeypatch, caplog):
    test_config.write_text("search:\n  test_mode: true\n  debug_log: true\n")
    monkeypatch.setenv("OPENAI_API_KEY", "private-openai-key")
    monkeypatch.setenv("FILE_SCAN_DATABASE_URL", "postgresql://reader:private-db-pass@localhost/db")
    monkeypatch.setattr(config, "load_config", forbidden)
    caplog.set_level(logging.DEBUG, logger="search.debug")
    with TestClient(api.create_app(config.load_search_settings(test_config))) as client:
        reply = client.post("/retrieval", json=request_body("private-openai-key private-db-pass"), headers=AUTH)
    assert reply.is_success
    entries = [json.loads(r.getMessage()) for r in caplog.records if r.name == "search.debug"]
    assert next(e["body"]["query"] for e in entries if e["event"] == "request") == "[REDACTED] [REDACTED]"


def test_debug_masks_configured_credentials_and_preserves_json_sql_binds(test_config, monkeypatch, caplog):
    from psycopg.types.json import Jsonb
    from search.debug_log import SearchDebugLog, configured_secrets

    test_config.write_text(yaml.safe_dump({
        "sources": [{"source_id": "s", "root": "share"}],
        "image_analysis": {"api_key_env": "SCAN_VISION_KEY"},
    }))
    monkeypatch.setenv("SCAN_VISION_KEY", "private-vision-key")
    monkeypatch.setenv("OPENAI_API_KEY", "private-embedding-key")
    monkeypatch.setenv("FILE_SCAN_DATABASE_URL", "postgresql://u:usr%40pw@localhost/db?password=opt%2Fpw")
    settings = config.load_search_settings(test_config)
    trace = SearchDebugLog("test-id", configured_secrets(settings))
    credentials = ["test-mode-key", "private-vision-key", "private-embedding-key",
                   "usr@pw", "usr%40pw", "opt/pw", "opt%2Fpw"]
    caplog.set_level(logging.DEBUG, logger="search.debug")
    trace.write("sql", parameters={"header": Jsonb({"cell": "A12", "values": credentials})})
    message = caplog.records[-1].getMessage()
    assert all(secret not in message for secret in credentials)
    assert json.loads(message)["parameters"]["header"] == {"cell": "A12", "values": ["[REDACTED]"] * len(credentials)}
    trace.write("candidate", content_text=" ".join(credentials))
    assert json.loads(caplog.records[-1].getMessage())["content_text"].split() == ["[REDACTED]"] * len(credentials)


@pytest.mark.parametrize("journal,file_output,enabled", [
    (True, False, True), (False, False, True), (True, True, True), (True, True, False),
])
def test_cli_writes_search_json_at_debug_priority(test_config, journal, file_output, enabled):
    settings = {"test_mode": True, "debug_log": enabled}
    if file_output:
        settings["debug_log_file"] = "api.log"
    test_config.write_text(yaml.safe_dump({"search": settings}))
    # 本番CLIのログ設定を独立したプロセスに適用し、stderrの出力を検証する。
    script = """
import logging.config, os, sys, uvicorn
from fastapi.testclient import TestClient
from search.cli import main
if sys.argv[2] == 'True':
    stat = os.fstat(2)
    os.environ['JOURNAL_STREAM'] = f'{stat.st_dev}:{stat.st_ino}'
else:
    os.environ.pop('JOURNAL_STREAM', None)
def serve(app, **kwargs):
    logging.config.dictConfig(kwargs['log_config'])
    with TestClient(app) as client:
        assert client.post('/retrieval').status_code == 401
uvicorn.run = serve
sys.exit(main(['serve', '--config', sys.argv[1]]))
"""
    proc = subprocess.run([sys.executable, "-c", script, str(test_config), str(journal)],
                          capture_output=True, text=True, check=True)
    lines = proc.stderr.splitlines()
    files = list(test_config.parent.glob("api-????-??-??.log"))
    if file_output:
        assert lines == []
        if not enabled:
            assert files == []
            return
        assert len(files) == 1
        lines = files[0].read_text().splitlines()
    assert len(lines) == 2
    assert all(line.startswith("<7>") == (journal and not file_output) for line in lines)
    assert [json.loads(line.removeprefix("<7>"))["event"] for line in lines] == ["received", "response"]


@pytest.mark.parametrize("filename", ["", "/var/log/", "log/..", True, ["log"]])
def test_debug_file_requires_filename(test_config, filename):
    test_config.write_text(yaml.safe_dump({"search": {"test_mode": True, "debug_log_file": filename}}))
    with pytest.raises(ConfigError, match="search.debug_log_file"):
        config.load_search_settings(test_config)


def test_daily_debug_file_retries_after_rollover_failure(tmp_path, monkeypatch, caplog):
    from search.debug_log import DailyDebugFileHandler

    handler = DailyDebugFileHandler(tmp_path / "debug.log")
    record = logging.makeLogRecord({"created": datetime(2037, 3, 4).timestamp(), "msg": "非公開の本文"})
    try:
        with monkeypatch.context() as patch:
            def denied():
                raise PermissionError("write denied")
            patch.setattr(handler, "_open", denied)
            handler.handle(record)
        assert "search_debug_file_write_failed" in caplog.text and record.msg not in caplog.text
        handler.handle(record)
    finally:
        handler.close()
    assert (tmp_path / "debug-2037-03-04.log").read_text() == record.msg + "\n"


def test_daily_debug_files_roll_over_and_append(test_config):
    from search.debug_log import DailyDebugFileHandler

    test_config.write_text("search:\n  test_mode: true\n  debug_log_file: logs/検索.log\n")
    base = config.load_search_settings(test_config).debug_log_file
    assert base == test_config.parent / "logs/検索.log"
    base.parent.mkdir()
    for batch in ([(1, 23, "前日"), (2, 0, "翌日")], [(2, 14, "再起動")]):
        handler = DailyDebugFileHandler(base)
        try:
            for day, hour, message in batch:
                record = logging.makeLogRecord({
                    "created": datetime(2026, 11, day, hour).timestamp(), "msg": message,
                })
                handler.handle(record)
        finally:
            handler.close()
    assert base.with_name("検索-2026-11-01.log").read_text() == "前日\n"
    following = base.with_name("検索-2026-11-02.log")
    assert following.read_text() == "翌日\n再起動\n"
    assert following.stat().st_mode & 0o077 == 0


def test_deadline_while_receiving_body(test_config, caplog):
    settings = replace(config.load_search_settings(test_config), total_timeout=0.02)
    app = api.create_app(settings)

    async def slow_body():
        yield b"{"
        await asyncio.sleep(1)
        yield b"}"

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(
                "/search-with-status", content=slow_body(),
                headers=AUTH | {
                    "Content-Type": "application/json", "X-Gateway-Request-ID": "private-value"
                },
            )

    result = asyncio.run(run())
    assert result.status_code == 504
    data = result.json()
    assert data["stage"] == "request_body" and data["timeout_kind"] == "request_deadline"
    assert result.headers["x-request-id"] == data["request_id"]
    assert "gateway_request_id=-" in caplog.text and "private-value" not in caplog.text


def test_fixed_response_without_database_or_embedding(test_config, monkeypatch):
    monkeypatch.setattr(config, "load_config", forbidden)
    monkeypatch.setattr(api, "async_database", forbidden)
    monkeypatch.setattr(api, "RetrievalService", forbidden)

    class ForbiddenEngine:
        def __getattr__(self, name):
            forbidden()

    settings = config.load_search_settings(test_config)
    assert settings.test_mode is True
    assert settings.ingestion is None
    app = api.create_app(settings, engine=ForbiddenEngine(), embedder=forbidden)
    assert app.state.service is None
    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["execution_mode"] == "test"
        assert health.json()["database"] == "not_used"
        assert client.get("/openapi.json").status_code == 200
        expected_records = None
        request_ids = set()
        for query in ("DB未接続の質問", "別の質問", "機密テスト入力"):
            for route in ("/search-with-status", "/retrieval"):
                response = client.post(route, json=request_body(query), headers=AUTH)
                assert response.status_code == 200, response.text
                data = response.json()
                assert len(data["records"]) == 1
                record = data["records"][0]
                assert record["content"] == CONTENT
                assert record["metadata"]["test_mode"] is True
                assert "source_ref" not in record["metadata"]
                assert query not in response.text
                if expected_records is None:
                    expected_records = data["records"]
                assert data["records"] == expected_records
                if route == "/search-with-status":
                    request_ids.add(data["request_id"])
                    status = data["retrieval_status"]
                    assert status["execution_mode"] == "test"
                    assert status["coverage_state"] == "unknown"
                    assert status["resolved_release_id"] is None
                    assert status["embedding_profile_id"] is None
                    assert status["pending_updates"] is None
                else:
                    assert set(data) == {"records"}
        assert len(request_ids) == 3
        assert client.get("/sources/any-publication", headers=AUTH).status_code == 404


@pytest.mark.parametrize("route", ["/search-with-status", "/retrieval"])
def test_test_mode_preserves_authentication_and_validation(test_config, route):
    with TestClient(api.create_app(config.load_search_settings(test_config))) as client:
        assert client.post(route, json=request_body()).status_code == 401
        assert client.post(route, json={}, headers=AUTH).status_code == 422
        invalid = request_body() | {"test_mode": False}
        assert client.post(route, json=invalid, headers=AUTH).status_code == 422
        assert client.post(route, content="not JSON", headers=AUTH).status_code == 415


@pytest.mark.parametrize("section", [{}, {"search": {}}, {"search": {"test_mode": False}}])
def test_normal_mode_is_default(tmp_path, monkeypatch, section):
    path = tmp_path / "config.yaml"
    raw = {"sources": [{"source_id": "sample", "root": "share"}]} | section
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setenv("FILE_SCAN_SEARCH_API_KEY", "test-mode-key")
    settings = config.load_search_settings(path)
    assert settings.test_mode is False
    assert settings.ingestion.sources[0].source_id == "sample"


@pytest.mark.parametrize("mode", ["true", "false", 1, 0, None, [], {}])
def test_mode_requires_yaml_boolean(test_config, mode):
    test_config.write_text(yaml.safe_dump({"search": {"test_mode": mode}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="search.test_mode"):
        config.load_search_settings(test_config)


@pytest.mark.parametrize("minimum", [-0.1, 1.1, "0.5", True, float("nan")])
def test_semantic_minimum_rejects_invalid_yaml_values(test_config, minimum):
    text = yaml.safe_dump({"search": {"test_mode": True, "semantic_min_cosine_similarity": minimum}})
    test_config.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="search.semantic_min_cosine_similarity"):
        config.load_search_settings(test_config)


@pytest.mark.parametrize("section", [None, "true", [], True])
def test_search_section_requires_mapping(test_config, section):
    test_config.write_text(yaml.safe_dump({"search": section}), encoding="utf-8")
    with pytest.raises(ConfigError, match="search"):
        config.load_search_settings(test_config)


def test_connection_key_is_required_in_test_mode(test_config, monkeypatch):
    monkeypatch.delenv("FILE_SCAN_SEARCH_API_KEY")
    with pytest.raises(ConfigError, match="FILE_SCAN_SEARCH_API_KEY"):
        config.load_search_settings(test_config)


def test_cli_serves_test_mode_without_ingestion_config(test_config, monkeypatch):
    import uvicorn

    calls = []
    monkeypatch.setattr(cli, "load_config", forbidden)
    monkeypatch.setattr(cli, "open_database", forbidden)
    monkeypatch.setattr(api, "async_database", forbidden)
    monkeypatch.setattr(api, "RetrievalService", forbidden)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    assert cli.main(["serve", "--config", str(test_config)]) == 0
    assert len(calls) == 1
    app, options = calls[0]
    assert options["host"] == "127.0.0.1"
    with TestClient(app) as client:
        response = client.post("/retrieval", json=request_body(), headers=AUTH)
        assert response.status_code == 200
        assert response.json()["records"][0]["content"] == CONTENT
