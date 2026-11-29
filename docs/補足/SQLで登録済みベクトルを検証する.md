# SQLで登録済みベクトルを検証する

ファイル取込後は、PostgreSQLの `SELECT` で「どのファイルのどの文章にベクトルが付いたか」を確認できます。キーワードはそのまま検索できます。自然文の質問で意味が近い文章を探す場合は、登録時と同じモデル・次元で質問をベクトル化し、保存済みベクトルとの距離を計算します。

以下は取込先のDBに `psql` で接続して実行する例です。`demo` は設定ファイルの `knowledge_id` に置き換えてください。取込側の選択世代を直接読むので、公開前の下書きも確認できます。[ファイル取込仕様](../file-scan/仕様書.md)

## 1. キーワードで本文と登録状態を確認する

`E001` を含む検索用テキスト（`search_text`）を探し、元ファイル名、引用用の本文（`content_text`）、実際に保存されたベクトルの次元数を並べます。検索用テキストには見出しなども含まれるため、本文の先頭にキーワードが現れない場合もあります。

```sql
SELECT d.source_key AS file_name, left(c.content_text, 100) AS excerpt,
       vector_dims(e.embedding) AS dims, e.embedding_profile_id,
       c.generation_id, c.chunk_id
FROM winnap.selected_generations AS s
JOIN winnap.documents AS d USING (document_id)
JOIN winnap.chunks AS c USING (generation_id)
LEFT JOIN winnap.chunk_embeddings AS e USING (generation_id, chunk_id)
WHERE s.knowledge_id = 'demo'
  AND c.search_text ILIKE '%E001%'
ORDER BY d.source_key, c.chunk_id, e.embedding_profile_id
LIMIT 20;
```

| 結果 | 読み方 |
| --- | --- |
| 本文があり、`dims` とプロファイルIDが `NULL` | 文章を取り込み済みで、そのチャンクにはまだベクトルがありません。ベクトル登録は `file-scan embed` が行います。 |
| 本文と次元数が表示される | その行のプロファイルでベクトルが登録されています。同じチャンクを複数の設定でベクトル化した場合は、設定ごとに1行返ります。 |
| 0件 | 指定したナレッジの選択世代では、その文字列に一致するチャンクがありません。対象のナレッジ、取込世代、キーワードを確認します。 |

`selected_generations` がナレッジ内の文書ごとの抽出世代を選び、`chunks` が文章を、`chunk_embeddings` がその文章に割り当てたベクトルを持ちます。文章とベクトルの対応には `generation_id` と `chunk_id` の両方を使います。[取込DBのテーブル定義](../../sql/postgresql/schema-v3.sql)

## 2. 比較に使うベクトルを用意する

### 保存済みの文章を基準にする場合

外部APIを呼ばずに、SQLだけで距離計算を試せます。手順1で確認した**ベクトル登録済みの同じ1行**から、3つのIDを順に入力してください。次の `\gset` は取得したベクトルを `psql` の変数に保存します。このSELECTの末尾にはセミコロンを付けません。

```psql
\prompt 'generation_id: ' generation_id
\prompt 'chunk_id: ' chunk_id
\prompt 'embedding_profile_id: ' profile_id

SELECT e.embedding::text AS query_vector, e.embedding_profile_id AS profile_id
FROM winnap.chunk_embeddings AS e
WHERE e.generation_id = :'generation_id'
  AND e.chunk_id = :'chunk_id'
  AND e.embedding_profile_id = :'profile_id'
\gset
```

### 自然文の質問を基準にする場合

たとえば「ユーザーIDを空欄にするとどうなりますか？」という質問を使います。手順1で選んだプロファイルのモデルと次元数は、下の表から確認できます。

```sql
SELECT embedding_profile_id, provider, model, dimensions, input_version
FROM winnap.embedding_profiles
ORDER BY embedding_profile_id;
```

対象のモデルと次元数を指定してEmbedding APIに質問文を渡します。その応答の数値配列全体（角括弧を含む）と、対応するプロファイルIDを次のように入力します。プロジェクトの検索APIは、質問のベクトル化をアプリ側で行っています。[質問ベクトルの生成処理](../../src/search/service.py)

```psql
\prompt 'embedding_profile_id: ' profile_id
\prompt '質問のベクトル: ' query_vector
```

## 3. 類似度の高い順に本文を読む

手順2と同じ `psql` セッションで実行します。`<=>` はpgvectorのコサイン距離で、小さいほど近い値です。表示には「1 − 距離」を使うので、1に近い順に本文を読めます。同じプロファイルのベクトルだけを比較します。

```sql
SELECT d.source_key AS file_name,
       round((1 - (e.embedding <=> :'query_vector'::vector))::numeric, 4) AS similarity,
       left(c.content_text, 100) AS excerpt
FROM winnap.selected_generations AS s
JOIN winnap.documents AS d USING (document_id)
JOIN winnap.chunks AS c USING (generation_id)
JOIN winnap.chunk_embeddings AS e USING (generation_id, chunk_id)
WHERE s.knowledge_id = 'demo'
  AND e.embedding_profile_id = :'profile_id'
ORDER BY e.embedding <=> :'query_vector'::vector, c.generation_id, c.chunk_id
LIMIT 5;
```

## サンプルでの検証結果

同梱の「ユーザー登録.md」を一時PostgreSQLに取り込み、4つのチャンクに検証用の3次元ベクトルを割り当てました。`E001` を含むチャンクの保存済みベクトルを基準にすると、次の順序になりました。表には各チャンクの本文の先頭を示します。[サンプル原本](../../examples/input/ユーザー登録.md)

| 類似度 | ファイル | 本文の先頭 |
| ---: | --- | --- |
| 1.0000 | ユーザー登録.md | E001はユーザーIDの未入力を示します。 |
| 0.8000 | ユーザー登録.md | ユーザーIDは必須です。半角英数字で最大20文字を入力します。 |
| 0.0000 | ユーザー登録.md | 1. 入力内容を確認します。 |
| 0.0000 | ユーザー登録.md | この文書は公開可能な架空のデータであり、実際の業務仕様ではありません。 |

**登録と距離計算**は、既知の文章が自分自身との比較で類似度約1に戻ることで確認できます。上表の数値は検証用ベクトルでの実測値です。**業務上の検索品質**を評価する場合は、実際に使用するモデルで言い換えた質問をベクトル化し、期待する文章が何位に出たかを確認します。

**利用者が見る検索順位**を調べる場合は、公開後に通常モードの `POST /search-with-status` を使います。検索APIは公開版の条件を確認し、意味の近さ・全文一致・識別子一致の3つの順位を統合します。上のSQLには公開判定やこの順位統合が含まれないため、SQLの類似度とAPIの `score` は異なる指標です。[検索API仕様](../file-search/仕様書.md#検索と根拠の組み立て)
