# Auto Cortex Agent Creator

テーブルを選択するだけで，Snowflake の **Semantic View** と **Cortex Agent** を自動生成する Streamlit アプリである．データ分析に不慣れなライトユーザでも，YAML やスペックを手書きすることなく，自然言語で問い合わせ可能な Agent を立ち上げられることを目的とする．

> 本リポジトリの背景・設計意図・実装上の知見は，別途 Qiita 記事にまとめている（[関連記事](#関連記事)を参照）．

---

## 特徴（Features）

- テーブルを選ぶだけで Semantic View の YAML を自動生成する．
- `SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML` で Semantic View を作成する．
- `CREATE AGENT ... FROM SPECIFICATION` で Cortex Agent を作成する（Semantic View を text-to-SQL ツールとして組み込む）．
- 作成した Agent（または既存 Agent）を，アプリ内でその場でチャットテストできる．
- 実行された SQL と結果セットをインライン表示する．

## アーキテクチャ

```text
[ユーザー] → [Streamlit App] → [テーブル選択]
                                     ↓
                     [Semantic View YAML を自動生成]
                                     ↓
             [SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML で作成]
                                     ↓
             [CREATE AGENT ... FROM SPECIFICATION で作成]
                                     ↓
             [DATA_AGENT_RUN でその場でテスト]
```

## 前提条件（Prerequisites）

- Snowflake アカウント（Cortex Agents / Semantic View が利用可能なこと）．
- Streamlit in Snowflake の実行環境．
- 対象テーブルへの参照権限，および Semantic View / Agent の作成権限を持つロール．
- Cortex 関連機能（`SNOWFLAKE.CORTEX.DATA_AGENT_RUN` 等）の利用権限．

> 利用可能なリージョン・エディション・権限はアカウント設定に依存する．エラー時はロールと Cortex 機能の有効化を確認されたい．

## セットアップ / デプロイ

### 1. Streamlit in Snowflake としてデプロイ（推奨）

[Snowflake CLI](https://docs.snowflake.com/en/developer-guide/snowflake-cli/index) を用いる場合の例を示す．`snowflake.yml` 内の `<YOUR_WAREHOUSE>` を自身のウェアハウス名に置き換えること．

```bash
# 接続プロファイルの作成（初回のみ）
snow connection add

# デプロイ
snow streamlit deploy --replace
```

### 2. ローカルで動かす場合

ローカル実行には，Snowflake への接続情報を `.streamlit/secrets.toml` に設定する必要がある（本ファイルは `.gitignore` 済み．**コミットしないこと**）．

```bash
pip install -r requirements.txt
streamlit run streamlit_app.py
```

`.streamlit/secrets.toml` の例:

```toml
[connections.snowflake]
account = "<YOUR_ACCOUNT>"
user = "<YOUR_USER>"
authenticator = "externalbrowser"   # または password / keypair 等
role = "<YOUR_ROLE>"
warehouse = "<YOUR_WAREHOUSE>"
```

## 使い方（Usage）

アプリは4つのステップで構成される．

1. **テーブル選択** — データベース → スキーマ → テーブル（複数可）を選ぶ．カラム情報のプレビューも可能．
2. **Agent 設定** — Agent 名，Semantic View 名，作成先スキーマ，最大カラム数を指定する．
3. **作成実行** — ボタン一つで Semantic View と Agent を自動構築する．生成された YAML も確認できる．
4. **Agent テスト** — 作成した（または既存の）Agent にチャット形式で質問し，実行 SQL と結果をその場で確認する．

## 実装メモ / ハマりどころ

構築を通じて判明した，Snowflake 側の仕様上の要点を記録しておく．

| 事象 | 原因 | 対策 |
|---|---|---|
| `internal error`（Agent 呼び出し時） | プロファイル未設定，またはスペック不正 | `ALTER AGENT ... SET PROFILE`（`display_name`）＋ 正しいスペック形式 |
| `invalid identifier 'xxx'` | 小文字カラム名の未クォート | `expr` を `"col_name"` とダブルクォート |
| `Duplicate expression name` | カラム重複，または `expr` 未指定 | 重複排除（`seen_cols`）＋ `expr` を明示 |
| `fetch_pandas_all NotSupported` | `SHOW` 結果の取得方法 | `session.sql().collect()` を使う |
| `aliases for Columns` | `session.sql()` で DDL を実行 | `session.connection.cursor().execute()` を使う |
| `unexpected 'AGENT'` | `CREATE CORTEX AGENT` は不正 | `CREATE AGENT` を使う |
| スペックが空になる | `SPEC = $$...$$` で作成 | `FROM SPECIFICATION $$...$$` を使う |
| YAML は valid だが作成されない | 引数が `TRUE, TRUE`（検証のみ） | `FALSE, FALSE` で実際に作成 |

要点:

- `tool_resources` のキーは **ツール名（`tool_spec.name`）** と一致させる（型名 `cortex_analyst_text_to_sql` をキーにしない）．
- リソースは `semantic_view`（`semantic_view_fqn` ではない）で指定し，`execution_environment` を含める．
- `DATA_AGENT_RUN` のリクエストに `"stream": false` を含めるとエラーになる．

## 制限事項（Limitations）

- カラム分類はデータ型ベースの発見的手法であり，ID 列が「合計を取るメジャー」に分類されるなど，意味的に不適切な分類が生じうる．生成後の手直しを推奨する．
- 生成される Semantic View は簡易版であり，同義語・検証済みクエリ・テーブル間リレーションは付与しない．
- カラム数の多いテーブル（目安として数十列以上）では Agent 呼び出しが不安定になる場合があるため，最大カラム数で制限している．

## ファイル構成

```text
auto-cortex-agent-creator/
├── streamlit_app.py        # メインアプリ（全機能）
├── requirements.txt        # 依存パッケージ
├── snowflake.yml           # Streamlit in Snowflake デプロイ定義（要編集）
├── .streamlit/
│   └── config.toml         # Streamlit 設定
├── .gitignore
├── LICENSE
└── README.md
```

## 関連記事

- Qiita: **（公開後に URL を追記）**

## ライセンス（License）

本リポジトリは MIT License の下で公開する．詳細は [LICENSE](./LICENSE) を参照．`LICENSE` 内の `<YEAR>` と `<COPYRIGHT HOLDER>` は自身の情報に置き換えること．
