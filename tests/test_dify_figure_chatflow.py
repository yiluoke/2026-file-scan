"""画像付きChatflowのStudio用コードを、複製元のコードに設計どおり適用して試す。"""

import json
import re
from copy import deepcopy

import pytest

from test_dify_chatflow_examples import SPEC as BASE, api_body


SPEC = BASE.with_name("2026-12-03-dify-cited-figures-chatflow-design.md")
PUBLICATION = "sha256:" + "a" * 64


def example(document, heading):
    section = document.split(heading + "\n", 1)[1]
    return re.search(r"^```python\n(.*?)^```$", section, re.M | re.S)[1]


def load_main(code):
    scope = {}
    exec(compile(code, str(SPEC), "exec"), scope)
    return scope["main"]


@pytest.fixture(scope="module")
def nodes():
    base, design = (path.read_text(encoding="utf-8") for path in (BASE, SPEC))
    prepare = example(base, "### 09 応答検査・根拠整形（Code）")
    insert = prepare.index("    # 同点なら")
    prepare = (
        prepare[:insert]
        + example(design, "#### 09 の追記行")
        + prepare[insert:]
        + "\n"
        + example(design, "#### 09 の追加関数")
    )
    cite = example(base, "### 12 引用検査・表示整形（Code）")
    cite = (
        cite[: cite.index("    except (KeyError", cite.index("def main("))]
        + example(design, "#### 12 の末尾")
        + "\n"
        + example(design, "#### 12 の追加関数")
    )
    return {
        9: load_main(prepare),
        12: load_main(cite),
        29: load_main(example(design, "#### 29 のコード")),
        31: load_main(example(design, "#### 31 のコード")),
    }


def figure(n):
    occurrence = f"sha256:{n:064x}"
    return {
        "asset_id": f"sha256:{n + 100:064x}",
        "occurrence_id": occurrence,
        "asset_role": "region_image",
        "image_ref": f"/sources/{PUBLICATION}/images/{occurrence}",
    }


def answer(nodes, assets, refs, *, verdict="answered"):
    payload = api_body("complete", "matched")
    original = payload["records"][0]
    records = []
    for idx, items in enumerate(assets):
        row = deepcopy(original)
        row["metadata"].update(
            publication_id=PUBLICATION,
            evidence_id=f"hit{idx}",
            source_locations=[{"format": "pdf", "page_number": 5 + idx}],
            related_assets=items,
        )
        records.append(row)
    payload["records"] = records
    payload["retrieval_status"]["returned_records"] = len(records)
    prepared = nodes[9](status_code=200, body=json.dumps(payload), headers={})
    assert prepared["route"] == "answer" and "/sources/" not in prepared["evidence_json"]
    claims = [
        {"text": "上限は1回です。", "refs": [{"ref": ref, "quote": quote}]} for ref, quote in refs
    ]
    draft = {"claims": claims, "missing": "", "verdict": verdict}
    args = {key: prepared[key] for key in ("evidence_json", "citation_map_json", "coverage_note")}
    return nodes[12](draft=draft, **args)


def test_uses_only_citations_and_deduplicates_in_source_order(nodes):
    result = answer(
        nodes,
        [[figure(1)], [figure(2), figure(2)], [figure(2), figure(3)]],
        [("S3", "1回"), ("S2", "1回")],
    )
    assert [item["path"] for item in result["figures"]] == [figure(i)["image_ref"] for i in (2, 3)]
    assert "[S2]" in result["figures"][0]["caption"] and "p.6" in result["figures"][0]["caption"]
    assert "[S3]" in result["figures"][1]["caption"] and "p.7" in result["figures"][1]["caption"]
    assert nodes[29](result["figures"][0]) == result["figures"][0]


def test_failed_or_insufficient_answer_has_no_figures(nodes):
    invalid = answer(nodes, [[figure(1)]], [("S1", "1回"), ("S1", "誤った引用")])
    assert invalid["figures"] == [] and "照合" in invalid["display_text"]
    empty = answer(nodes, [[figure(1)]], [], verdict="insufficient")
    assert empty["figures"] == [] and "確認できません" in empty["display_text"]


@pytest.mark.parametrize(
    "assets",
    [
        None,
        [],
        [None],
        [figure(1) | {"asset_role": "other"}],
        [figure(1) | {"occurrence_id": figure(2)["occurrence_id"]}],
        [figure(1) | {"image_ref": "https://example.com/image"}],
        [figure(1) | {"image_ref": figure(1)["image_ref"] + "?mode=history"}],
        [
            figure(1)
            | {"image_ref": figure(1)["image_ref"].replace(PUBLICATION, "sha256:" + "b" * 64)}
        ],
    ],
)
def test_missing_or_ineligible_reference_keeps_text(nodes, assets):
    result = answer(nodes, [assets], [("S1", "1回")])
    assert result["figures"] == [] and "出典" in result["display_text"]


def test_limit_applies_after_deduplication(nodes):
    assets = [figure(i) for i in (1, 1, 2, 3, 4)]
    result = answer(nodes, [assets], [("S1", "1回")])
    assert [item["path"] for item in result["figures"]] == [
        figure(i)["image_ref"] for i in (1, 2, 3)
    ]
    assert "4件" in result["display_text"] and "3件" in result["display_text"]


def test_original_picture_on_published_derived_excel_evidence(nodes):
    payload = api_body("incomplete", "matched")
    row = payload["records"][0]
    image = figure(1) | {"asset_role": "original_image"}
    row.update(title="商品設計書", content="商品登録画面の説明です。")
    row["metadata"].update(
        publication_id=PUBLICATION,
        related_assets=[image],
        artifact_type="derived",
        source_locations=[
            {"format": "xlsx", "sheet_name": "画面", "anchor_row": 3, "anchor_column": 2}
        ],
    )
    response = nodes[9](200, json.dumps(payload), {})
    draft = {
        "verdict": "answered",
        "missing": "",
        "claims": [
            {
                "text": "資料には商品登録画面の説明があります。",
                "refs": [{"ref": "S1", "quote": "商品登録画面"}],
            },
        ],
    }
    result = nodes[12](
        draft, response["evidence_json"], response["citation_map_json"], response["coverage_note"]
    )
    assert result["figures"] == [
        {
            "path": image["image_ref"],
            "caption": "引用図 [S1] 商品設計書（派生説明）、シート「画面」（行3・列2）",
        },
    ]
    assert response["coverage_note"] in result["display_text"]


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (200, {"Content-Type": "image/png"}, "yes"),
        (200, {"content-type": "image/jpeg; charset=binary"}, "yes"),
        (404, {"Content-Type": "image/png"}, "no"),
        (200, {"Content-Type": "application/octet-stream"}, "no"),
        (200, {"Content-Type": "text/html"}, "no"),
        (200, {}, "no"),
    ],
)
def test_download_status_and_mime(nodes, status, headers, expected):
    assert nodes[31](status, headers)["show"] == expected
