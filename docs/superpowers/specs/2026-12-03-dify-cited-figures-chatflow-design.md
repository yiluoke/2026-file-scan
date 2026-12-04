# Dify Chatflow 設計書　引用した図を表示する公開資料検索

このChatflowは、設計書を検索して出典付きの回答を返し、回答で引用した箇所に画面キャプチャや図があれば、その直後に図を表示する。たとえば「商品登録画面を見せてください」という質問で、商品登録と商品照会の両方が検索に当たっても、回答で商品登録だけを引用した場合はその図だけが表示対象になる。

## Studio に別アプリを作成する

1. 出典付き回答のChatflowを複製し、新しいChatflowを **公開資料検索（引用図付き）** と命名する。初めて構築する環境では、新規Chatflowに基本設計の01〜26を設定してから以下の変更を適用する。新しいアプリID・WebアプリURLを受入記録に残す。[複製元のStudio設定と配線](2026-11-21-dify-chatflow-design.md#studio-setup)
2. 複製先に `SEARCH_BASE_URL`（管理者設定のHTTPS、末尾の `/` を除く）、`SEARCH_API_KEY`（Secret）、`KNOWLEDGE_ID` を設定する。08の検索と30の画像取得は、同じ検索APIとBearerキーを使う。検索VMの画像取得パスにもDifyから接続できることを確認する。
3. 複製先の09・11・12を下記のとおり編集し、13の後ろに27〜35を追加する。01〜08、10、14〜26の設定は基本設計を使用する。公開操作は受入後、新しいアプリで行う。

検索対象は基本設計と同じく既定の現行版。必要な入力は通常モードの `POST /search-with-status` が返す `records[].metadata.related_assets[].image_ref` である。既存の公開資料でこれが得られれば再取込は不要。AI画像説明を検索する場合は、原図に照合した説明を含めて公開した資料を用意する。テストモードは検索への接続確認に使い、画像表示の受入には実資料を使う。[原本・画像の取得仕様](../../file-search/仕様書.md#原本画像の取得) ／ [画像説明の取込と公開](../../file-scan/仕様書.md#画像の説明)

## 回答の例と選択規則

| 検索と回答の結果 | 利用者に表示する内容 |
| --- | --- |
| 引用した `[S2]` に商品登録画面のPNGがある | 出典付き本文、続けて「引用図 [S2] 商品設計書（派生説明）、p.12」と該当PNG。「派生説明」は説明文がAI由来の場合に付く。画像はAPIから取得した実物 |
| 引用した箇所に図がなく、同じページの別の検索結果に図がある | 本文と、確認できた出典位置まで |
| 引用した箇所に複数の図がある | 出典番号順、同一出典内はAPIの順。各図の直前に引用番号・資料名・位置を表示。同じ公開版の同じ画像出現は1回 |
| 画像取得時に公開が取り消された、または画像を読み込めなかった | 回答本文を表示し、該当の引用番号の下に取得失敗を案内。次の図へ進む |

このアプリでは引用に対応する図を自動添付する。1回答の初期上限は**異なる画像出現3件**とし、超過時は総件数と表示対象件数を本文に添える。重複の単位は `publication_id` と `occurrence_id` の組で、同じ画像が別の場所に貼られている場合の出典を区別できる。検索結果の `related_assets` に含まれる範囲で数える。

## ノードと配線

`09.citation_map_json` にだけ画像参照を加える。11のLLM入力は従来の `evidence_json`。12は全主張の引用・原文・業務版の照合を終えてから表示対象を確定する。13で本文を一度届け、以降は同じターン内で図を順に添える。

```mermaid
flowchart TD
    H["08 公開資料を検索"] --> V["09 応答検査・根拠整形"]
    V --> G{"10 回答可否"}
    G -->|answer| L["11 回答生成"] --> C["12 引用検査・図の選択"]
    G -->|stop| S["20 検索状態の案内"]
    C --> A["13 出典付き回答"] --> F{"27 figures に要素があるか"}
    F -->|なし| E["終了"]
    F -->|あり| I["28 図ごとに順次実行"]
    subgraph P["28 の内部・1件分"]
        K["29 取得先とキャプション"] --> D["30 画像をGET"]
        D --> M["31 応答形式の確認"] --> B{"32 表示できるか"}
        B -->|はい| Y["33 キャプションと画像"]
        B -->|いいえ| N["34 キャプションと取得失敗案内"]
        D -->|Fail Branch| N
        M -->|Fail Branch| N
        K -->|Fail Branch| U["35 図の準備失敗案内"]
    end
    I -.各要素.-> K
```

### 09　表示用の対応表に画像参照を保持する

[基本設計の09](2026-11-21-dify-chatflow-design.md#node-09) の入出力と停止分岐を使用する。次の関数をノード内のトップレベルに追加する。入力はAPIのメタデータ。現行版の取得パスを公表済みのIDから組み立て、返された `image_ref` と完全に一致するものだけを残す。絶対URL、別の公開ID・出現ID、履歴クエリ、形式不明の参照は対象外になる。不備のある画像参照が同居していても本文は利用できる。[画像参照の組み立て](../../../src/search/evidence.py) ／ [IDの生成規則](../../../src/file_scan/profiles.py)

#### 09 の追加関数

```python
import re


def figure_paths(meta):
    digest = r"sha256:[0-9a-f]{64}"
    pub = meta["publication_id"]
    assets = meta.get("related_assets")
    if not re.fullmatch(digest, pub) or not isinstance(assets, list):
        return []
    paths = []
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("asset_role") not in ("original_image", "region_image"):
            continue
        occurrence = asset.get("occurrence_id")
        if not isinstance(occurrence, str) or not re.fullmatch(digest, occurrence):
            continue
        path = f"/sources/{pub}/images/{occurrence}"
        if asset.get("image_ref") == path and path not in paths:
            paths.append(path)
    return paths
```

`prepare` の最初の `for` 内、`citations[ref] = dict(...)` の直後に次の1行を置く。`evidence.append(...)` と `main` の返却項目は基本設計のものを使う。

#### 09 の追記行

```python
        citations[ref]["figure_paths"] = figure_paths(meta)
```

### 11　画面や図を求められたときの回答

複製先の11のシステムプロンプト末尾に次の指示を加える。入力変数と構造化出力は[基本設計の11](2026-11-21-dify-chatflow-design.md#node-11)を使用する。

> 利用者が画面や図を求め、根拠本文から対象を特定できるときは、どの画面・図についての記述かを一文で答え、対応する原文を引用してください。図の取得結果は後続ノードが案内します。外観や添付の成否を推測せず、資料から対象を特定できない場合は根拠不足として扱ってください。

### 12　引用検査に合格した出典から図を選ぶ

[基本設計の12](2026-11-21-dify-chatflow-design.md#node-12) に出力 `figures`（Array[Object]）を追加する。`display_text` は引き続きString。`used` は引用検査で採用された番号の集合である。`draft` の未検査の番号や、本文中の「[S1]」という文字から画像を選択しない。

#### 12 の追加関数

次をノード内のトップレベルに追加する。出典名・位置には同じノードの `plain` と `source_position` を使用する。位置は引用レコードが指す範囲であり、同じレコードに複数の図がある場合は共通の出典として表示する。Excelの貼付位置が行・列アンカーで返った場合は、シート名に起点を補う。

```python
def figure_position(loc):
    position = source_position(loc)
    row, column = loc.get("anchor_row"), loc.get("anchor_column")
    if (loc.get("format") in ("xlsx", "xlsm") and position and not loc.get("cell_range")
            and type(row) is int and row > 0 and type(column) is int and column > 0):
        return f"{position}（行{row}・列{column}）"
    return position


def cited_figures(sources, used):
    figures = []
    seen = set()
    for ref, source in sources.items():
        if ref not in used or not source.get("figure_paths"):
            continue
        places = dict.fromkeys(filter(None, map(figure_position, source["source_locations"])))
        position = "、".join(places) or "位置情報なし、根拠ID " + plain(source["evidence_id"])
        label = "（派生説明）" if source["artifact_type"] == "derived" else ""
        caption = f"引用図 [{ref}] " + plain(source["title"]) + label + "、" + position
        for path in source["figure_paths"]:
            if path not in seen:
                seen.add(path)
                figures.append({"path": path, "caption": caption})
    return figures
```

#### 12 の末尾

基本設計の `main` の末尾にある `except (KeyError, TypeError, ValueError, RecursionError):` から `return` までを、以下に差し替える。先頭行は `try` 内で全引用・出典の検査を通った後に実行する。途中の主張で照合が失敗しても、それ以前の主張に属する画像が残らない。

```python
        figures = cited_figures(sources, used)
    except (KeyError, TypeError, ValueError, RecursionError):
        lines = [FAIL]
        figures = []
    if coverage_note in COVERAGE and coverage_note:
        lines.append(coverage_note)
    if len(figures) > 3:
        lines.append(f"引用箇所に関連する図は{len(figures)}件です。先頭3件を表示対象にしました。")
    return {"display_text": "\n\n".join(lines), "figures": figures[:3]}
```

### 13・27・28　本文を表示して、図を1件ずつ処理する

| ノード | Studioの設定 |
| --- | --- |
| 13 出典付き回答（Answer） | 本文は `12.display_text`。後続に27を接続する |
| 27 図の有無（If-Else） | IF `12.figures` **is not empty** → 28。ELSEは後続なしで終了。09の停止分岐・11や12のFail Branchは基本設計の案内で終了する |
| 28 引用図の取得（Iteration） | Inputは `12.figures`、ParallelはOFF。29〜35を内部に置く。必須のOutput Selectorには `29.caption`（String）を選ぶ。集約した配列は回答に挿入しない。各図をその反復内で表示する。反復の予期しない障害は **Continue on Error** とする |

逐次実行では図のキャプションとファイルを同じ反復で返せる。たとえば2枚目の取得に失敗しても、3枚目の出典が2枚目の位置にずれない。[DifyのIteration](https://docs.dify.ai/en/cloud/use-dify/nodes/iteration) ／ [複数のAnswerと画像出力](https://docs.dify.ai/en/cloud/use-dify/nodes/answer)

### 29〜35　画像取得と表示

| ノード | 入出力・配線 |
| --- | --- |
| 29 取得先とキャプション（Code） | `item`（Object）← `28.item`。出力は `path`、`caption`（ともにString）。成功→30、Fail Branch→35 |
| 30 引用図を取得（HTTP Request） | `GET`。URL欄に変数ピッカーで `環境変数 SEARCH_BASE_URL` と `29.path` を連続して挿入する。Bodyなし。08と同じSecretによるBearer認証。初期値は接続3秒・読取10秒・書込5秒、自動リトライOFF。成功出力→31、Fail Branch→34。APIはこのURLでファイルを直接返す構成にする |
| 31 応答形式の確認（Code） | `status_code`（Number）← `30.status_code`、`headers`（Object）← `30.headers`。出力 `show`（String）。成功→32、Fail Branch→34 |
| 32 表示できるか（If-Else） | ANDで `31.show is yes` かつ `30.files is not empty`。IF→33、ELSE→34。JSONのエラー本文やHTMLをファイルとして表示しない |
| 33 キャプションと画像（Answer） | 1行目に `29.caption`、次に空行と `30.files`（Array[File]）を**ファイル変数として直接挿入**。この反復はここで終了 |
| 34 取得失敗の案内（Answer） | `29.caption` と「この図を表示できませんでした。」を表示して次の反復へ。HTTPエラー本文・URL・鍵を回答に入れない |
| 35 図の準備失敗の案内（Answer） | 「引用図を1件表示できませんでした。」を表示して次の反復へ。失敗した29の出力は参照しない |

HTTP Requestがダウンロードしたファイルは `files` に入る。画像URLをMarkdownに埋め込むと利用者のブラウザーでBearer認証できないため、サーバー側で取得したファイルを渡す。共有接続キーはDifyのHTTPノードだけで利用する。新しいアプリの閲覧者と会話・添付の保存期間は対象資料に合わせる。APIの公開取り消しは以後のGETに適用されるため、Difyに配信済みの添付はDify側の保存対象として扱う。[DifyのHTTP Request](https://docs.dify.ai/en/cloud/use-dify/nodes/http-request) ／ [画像APIの応答形式](../../../src/search/api.py)

#### 29 のコード

```python
def main(item):
    return {"path": item["path"], "caption": item["caption"]}
```

#### 31 のコード

初版のインライン表示はPNG・JPEG・GIF・WebPを対象とする。APIが汎用バイナリを返した場合やTIFFなどの形式は34の案内に進む。

```python
def main(status_code, headers):
    media_type = ""
    for key, value in headers.items():
        if key.lower() == "content-type" and isinstance(value, str):
            media_type = value.partition(";")[0].strip().lower()
            break
    supported = media_type in ("image/png", "image/jpeg", "image/gif", "image/webp")
    return {"show": "yes" if status_code == 200 and supported else "no"}
```

## Preview の受入

新しいアプリのPreviewとWebアプリの両方で確認する。検索の `request_id`、Difyの実行ID・バージョン、期待する資料名・位置・画像出現IDを記録する。画像は公開版の原図と目視照合する。Webアプリでは、送信直後と同じ会話を開き直した後の両方で、本文・キャプション・画像の順序を確認する。Dify 1.16.0-rc1には反復内のAnswerが実行履歴に出ても会話に届かないという報告がある。[Difyの不具合報告](https://github.com/langgenius/dify/issues/38867)

| 試す条件 | 合格条件 |
| --- | --- |
| 商品登録・商品照会の2画面が検索され、登録画面だけを引用 | 商品登録のキャプチャだけが資料名・位置と一緒に出る。09のLLM用出力と11への入力に画像参照・鍵が入らない |
| 通常の本文だけがヒット、画像が未公開、または関連画像なし | 本文・出典が一度表示され、30へのGETは0回 |
| 1件の出現を2箇所で引用、または異なる4件を引用 | 同一出現は1回。4件の場合は件数注記と先頭3件が出典順に表示される |
| 引用不一致、根拠不足、テストモード、検索失敗 | それぞれ基本設計の案内が表示され、GETは0回 |
| 2枚目のGET中に404・401・503・タイムアウト。別試行で200のHTML・空の `files` | 本文と出典を保持し、その図だけに失敗案内。後続の成功画像には自身のキャプションが付く |
| 発行元が異なるURL、別の公開ID、または履歴クエリが混在 | 合致しない参照へのGETは0回。正しい参照と本文は利用できる |

ノード例の回帰テストは `.venv/bin/python -m pytest -q tests/test_dify_figure_chatflow.py tests/test_dify_chatflow_examples.py` で実行する。Studioでの配線、実資料との一致、ブラウザー内での画像表示は上記の受入で確認する。
