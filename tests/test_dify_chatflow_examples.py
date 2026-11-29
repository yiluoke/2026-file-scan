"""設計書に掲載した4つの Python ブロックを Studio と同じ引数で実行する。"""

import json
import re
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from search.models import SearchInput, SearchResponse
from search.stub import fixed_response


SPEC = (
    Path(__file__).resolve().parents[1]
    / "docs/superpowers/specs"
    / "2026-11-21-dify-chatflow-design.md"
)


@pytest.fixture(scope="module")
def nodes():
    functions = {}
    for section in re.split(r"(?=^#{2,3} )", SPEC.read_text(encoding="utf-8"), flags=re.M):
        heading = re.match(r"### (\d{2}) [^\n]+（Code）$", section, re.M)
        if not heading:
            continue
        number = int(heading[1])
        blocks = re.findall(r"^```python\n(.+?)^```$", section, re.M | re.S)
        assert len(blocks) == 1, f"ノード {number:02d} には単独で動く Python が1つ必要です"
        assert number not in functions
        namespace = {}
        exec(compile(blocks[0], f"{SPEC.name}:node-{number:02d}", "exec"), namespace)
        functions[number] = namespace["main"]
    assert set(functions) == {2, 5, 9, 12}
    return functions


def decide(nodes, raw, action, *, last="", pending="", subject="", clarification=""):
    first = nodes[2](raw=raw, last_query=last, pending_question=pending)
    assert first["route"] == "classify"
    decision = {"action": action, "subject": subject, "clarification": clarification}
    return nodes[5](question_input=first["question_input"], decision=decision, knowledge_id="test")


def test_question_and_followup(nodes):
    first = '日次締めで "E1203" が発生。\n二重計上はまだ確認していません。'
    request = decide(nodes, first, "original")
    parsed = SearchInput.model_validate_json(request["request_body"])
    assert request["route"] == "search" and parsed.query == first
    followup = decide(
        nodes, "その場合、再実行できますか？", "followup", last=first, subject="E1203"
    )
    assert first in followup["query"] and "再実行できますか" in followup["query"]
    assert decide(nodes, "再実行は？", "followup", last=first, subject="E1401")["route"] == "stop"


def test_clarification_and_new_subject(nodes):
    raw = "それは再実行できますか？"
    ask = decide(nodes, raw, "ask", clarification="どの処理ですか？")
    assert ask["route"] == "ask" and ask["next_pending"] == raw and not ask["request_body"]
    resumed = decide(nodes, "日次締めです", "resume", pending=raw, subject="日次締め")
    assert raw in resumed["query"] and "日次締めです" in resumed["query"]
    new = decide(nodes, "月次締めの手順", "original", last="E1203", pending=raw)
    assert new["query"] == "月次締めの手順"
    assert decide(nodes, "前の版は？", "history")["route"] == "stop"


@pytest.mark.parametrize("raw", ["　", "abc\x00def", "問" * 4001])
def test_invalid_input_stops_before_llm(nodes, raw):
    assert nodes[2](raw=raw, last_query="", pending_question="")["route"] == "stop"


def api_body(coverage, result):
    payload = fixed_response(str(uuid4()), "poc-v2")
    records = []
    if result == "matched":
        records.append(
            {
                "content": "再実行の上限は1回です。",
                "title": "日次手順書",
                "score": 0.8,
                "metadata": {
                    "publication_id": "pub1",
                    "publication_state": "published",
                    "target_release": "r1",
                    "evidence_id": "hit1",
                    "evidence_role": "hit",
                    "artifact_type": "source",
                    "excerpted": False,
                    "quality_flags": [],
                    "source_locations": [{"page_number": 12}],
                },
            }
        )
    payload["records"] = records
    payload["retrieval_status"].update(
        execution_mode="local_prototype",
        coverage_scope="configured_knowledge_release",
        resolved_release_id="r1",
        snapshot_id=str(uuid4()),
        message="検証用",
        coverage_state=coverage,
        result_state=result,
        returned_records=len(records),
    )
    SearchResponse.model_validate(payload)
    return payload


@pytest.mark.parametrize("coverage", ["complete", "incomplete", "unknown"])
@pytest.mark.parametrize("result", ["matched", "no_match", "budget_exhausted"])
def test_status_matrix_and_answer(nodes, coverage, result):
    response = nodes[9](status_code=200, body=json.dumps(api_body(coverage, result)), headers={})
    if result != "matched":
        assert response["route"] == "stop" and response["message"]
        return
    assert response["route"] == "answer"
    draft = {
        "verdict": "answered",
        "missing": "",
        "claims": [
            {
                "text": "上限は1回です。",
                "refs": [{"ref": "S1", "quote": "上限は1回です。"}],
            }
        ],
    }
    args = {k: response[k] for k in ("coverage_note", "citation_map_json", "evidence_json")}
    displayed = nodes[12](draft=draft, **args)["display_text"]
    assert all(value in displayed for value in ("上限は1回", "S1", "日次手順書", "12", "r1"))
    if coverage != "complete":
        assert response["coverage_note"] and response["coverage_note"] in displayed
    draft["claims"][0]["refs"][0]["quote"] = "上限は3回です。"
    rejected = nodes[12](draft=draft, **args)["display_text"]
    assert "照合" in rejected and "上限は1回" not in rejected


def test_stub_and_transport_error(nodes):
    body = fixed_response(str(uuid4()), "poc-v2")
    test_response = nodes[9](status_code=200, body=json.dumps(body), headers={})
    assert test_response["route"] == "stop" and "接続" in test_response["message"]
    for code, body in [(200, "<html>"), (503, "sensitive diagnostic detail")]:
        response = nodes[9](status_code=code, body=body, headers={})
        assert response["route"] == "stop" and body not in response["message"]


@pytest.mark.parametrize("malformation", ["empty", "live_record"])
def test_malformed_test_response_is_not_a_successful_connection_test(nodes, malformation):
    body = fixed_response(str(uuid4()), "poc-v2")
    if malformation == "empty":
        body["records"] = []
        body["retrieval_status"].update(result_state="no_match", returned_records=0)
    else:
        body["records"] = api_body("complete", "matched")["records"]
    response = nodes[9](status_code=200, body=json.dumps(body), headers={})
    assert response["route"] == "stop" and "形式" in response["message"]


def test_documented_request_via_actual_api_test_mode(nodes, tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from search import api, config

    key = "chatflow-test"
    monkeypatch.setenv("FILE_SCAN_SEARCH_API_KEY", key)
    path = tmp_path / "search.yaml"
    path.write_text("search:\n  test_mode: true\n", encoding="utf-8")
    request = decide(nodes, "「E1203」\nの発生条件は？", "original")
    with TestClient(api.create_app(config.load_search_settings(path))) as client:
        http = client.post(
            "/search-with-status",
            content=request["request_body"],
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
            },
        )
    result = nodes[9](status_code=http.status_code, body=http.text, headers=dict(http.headers))
    assert result["route"] == "stop" and "接続を確認" in result["message"]
    assert http.headers["x-request-id"] in result["message"]


def test_incomplete_table_evidence_and_validated_citations(nodes):
    body = api_body("incomplete", "matched")
    hit = body["records"][0]
    context = deepcopy(hit)
    context["metadata"].update(
        evidence_role="context", evidence_id="head1", supporting_hit_ids=["hit1"]
    )
    context["content"] = "再実行回数"
    body["records"].insert(0, context)  # API の並び順で文脈が先に来るケース。
    body["retrieval_status"]["returned_records"] = 2
    response = nodes[9](status_code=200, body=json.dumps(body), headers={})
    assert json.loads(response["evidence_json"])[0]["supports"] == ["S2"]
    args = {k: response[k] for k in ("coverage_note", "citation_map_json", "evidence_json")}
    claim = {"text": "上限は1回です。", "refs": [{"ref": "S1", "quote": "再実行回数"}]}
    draft = {"verdict": "partial", "claims": [claim], "missing": "実行条件"}
    assert "照合" in nodes[12](draft=draft, **args)["display_text"]
    claim["refs"].append({"ref": "S2", "quote": "上限は1回です。"})
    displayed = nodes[12](draft=draft, **args)["display_text"]
    assert all(value in displayed for value in ("S1", "S2", "実行条件", response["coverage_note"]))
    insufficient = {"verdict": "insufficient", "claims": [], "missing": "再実行の可否"}
    assert response["coverage_note"] in nodes[12](draft=insufficient, **args)["display_text"]
    context["metadata"]["publication_id"] = "another-publication"
    assert nodes[9](status_code=200, body=json.dumps(body), headers={})["route"] == "stop"


def test_known_ambiguity_and_limits(nodes):
    ask = decide(
        nodes, "それぞれの場合は？", "ask_followup", last="E1 と E2", clarification="どちらですか？"
    )
    assert ask["route"] == "ask" and "E1 と E2" in ask["next_pending"]
    assert (
        decide(nodes, "不明です", "ask", pending=ask["next_pending"], clarification="対象は？")[
            "route"
        ]
        == "stop"
    )
    assert (
        decide(nodes, "再実行は？", "followup", last="名" * 4000, subject="名")["route"] == "stop"
    )


def test_clarification_can_name_functions(nodes):
    ask = decide(
        nodes,
        "両方ですか？",
        "ask_followup",
        last="send_job と cancel_job",
        clarification="send_job と cancel_job のどちらですか？",
    )
    assert ask["route"] == "ask" and "cancel_job" in ask["message"].replace("\\_", "_")
