"""
Auto Cortex Agent Creator

テーブルを選択するだけで，Snowflake の Semantic View と Cortex Agent を自動生成する
Streamlit アプリ。Streamlit in Snowflake 上での動作を想定している。

フロー:
    テーブル選択
      -> Semantic View YAML を自動生成
      -> SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML で Semantic View を作成
      -> CREATE AGENT ... FROM SPECIFICATION で Cortex Agent を作成
      -> DATA_AGENT_RUN でその場でテスト
"""
import os
import json

import streamlit as st
import yaml

st.set_page_config(page_title="Auto Cortex Agent Creator", layout="wide")

conn = st.connection("snowflake", ttl=os.getenv("SNOWFLAKE_CONNECTION_TTL"))
session = conn.session()


# --------------------------------------------------------------------------
# Metadata helpers
#   Streamlit in Snowflake では SHOW 系は conn.query() だと fetch_pandas_all で
#   落ちるため，session.sql().collect() を用いる。
# --------------------------------------------------------------------------
def get_databases():
    rows = session.sql("SHOW DATABASES").collect()
    return [row["name"] for row in rows]


def get_schemas(database):
    rows = session.sql(f"SHOW SCHEMAS IN DATABASE IDENTIFIER('{database}')").collect()
    return [row["name"] for row in rows]


def get_tables(database, schema):
    rows = session.sql(
        f"SHOW TABLES IN SCHEMA IDENTIFIER('{database}.{schema}')"
    ).collect()
    return [row["name"] for row in rows]


def get_table_columns(database, schema, table):
    rows = session.sql(
        f"SHOW COLUMNS IN TABLE IDENTIFIER('{database}.{schema}.{table}')"
    ).collect()
    import pandas as pd
    return pd.DataFrame(
        [{"column_name": r["column_name"], "data_type": r["data_type"]} for r in rows]
    )


# --------------------------------------------------------------------------
# Step 1: Generate Semantic View YAML from table metadata
# --------------------------------------------------------------------------
def generate_semantic_view_yaml(name, database, schema, tables, max_cols=30):
    """Generate semantic view YAML from INFORMATION_SCHEMA metadata."""
    sv_tables = []
    for table_name in tables:
        cols_rows = session.sql(f"""
            SELECT COLUMN_NAME, DATA_TYPE, COMMENT
            FROM {database}.INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = '{schema}' AND TABLE_NAME = '{table_name}'
            ORDER BY ORDINAL_POSITION
        """).collect()

        dimensions = []
        measures = []
        time_dimensions = []
        seen_cols = set()

        numeric_prefixes = ("NUMBER", "DECIMAL", "NUMERIC", "INT", "INTEGER", "BIGINT",
                             "SMALLINT", "TINYINT", "FLOAT", "FLOAT4", "FLOAT8",
                             "DOUBLE", "REAL")
        time_prefixes = ("DATE", "TIMESTAMP", "DATETIME")

        for row in cols_rows:
            col_name = row["COLUMN_NAME"]
            col_key = col_name.upper()
            if col_key in seen_cols:
                continue
            seen_cols.add(col_key)
            if len(seen_cols) > max_cols:
                break

            # DATA_TYPE はパラメータ付き (例: NUMBER(38,0)) で返るため基本型を抽出
            raw_data_type = row["DATA_TYPE"].upper()
            base_type = raw_data_type.split("(")[0].strip()

            # 小文字を含むカラム名は case-sensitive のためダブルクォートが必須
            if col_name != col_name.upper():
                expr_name = f'"{col_name}"'
            else:
                expr_name = col_name

            col_entry = {"name": col_name, "expr": expr_name, "data_type": raw_data_type}
            if row["COMMENT"]:
                col_entry["description"] = row["COMMENT"]

            if base_type.startswith(time_prefixes):
                time_dimensions.append(col_entry)
            elif base_type.startswith(numeric_prefixes):
                col_entry["default_aggregation"] = "sum"
                measures.append(col_entry)
            else:
                dimensions.append(col_entry)

        table_def = {
            "name": table_name,
            "base_table": {"database": database, "schema": schema, "table": table_name},
        }
        if dimensions:
            table_def["dimensions"] = dimensions
        if time_dimensions:
            table_def["time_dimensions"] = time_dimensions
        if measures:
            table_def["measures"] = measures

        sv_tables.append(table_def)

    spec = {"name": name, "tables": sv_tables}
    return yaml.dump(spec, default_flow_style=False, allow_unicode=True, sort_keys=False)


# --------------------------------------------------------------------------
# Step 2: Create Semantic View
#   第3/第4引数は FALSE, FALSE で「実際に作成」。TRUE, TRUE は検証のみ。
# --------------------------------------------------------------------------
def create_semantic_view(fqn, yaml_content, target_db, target_schema):
    """Create or replace a semantic view via SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML."""
    schema_fqn = f"{target_db}.{target_schema}"
    query = (
        f"CALL SYSTEM$CREATE_SEMANTIC_VIEW_FROM_YAML("
        f"'{schema_fqn}', $${yaml_content}$$, FALSE, FALSE)"
    )
    # DDL は session.sql() だと Snowpark のエイリアスエラーになるため raw cursor を使う
    raw_conn = session.connection
    raw_conn.cursor().execute(query)


# --------------------------------------------------------------------------
# Step 3: Create Cortex Agent
#   - CREATE AGENT ... FROM SPECIFICATION を使う (SPEC = だと保存されない)
#   - tool_resources のキーは tool_spec.name と一致させる
#   - semantic_view (not semantic_view_fqn) で指定し execution_environment を含める
#   - 作成後に PROFILE 設定と COMMIT が必須 (未設定だと DATA_AGENT_RUN が internal error)
# --------------------------------------------------------------------------
def create_agent(agent_fqn, semantic_view_fqn, agent_name):
    """Create a Cortex Agent that uses the semantic view as a text-to-SQL tool."""
    spec_yaml = f"""models:
  orchestration: auto
orchestration: {{}}
tools:
  - tool_spec:
      type: cortex_analyst_text_to_sql
      name: {agent_name}_tool
      description: "Answer data questions using {semantic_view_fqn}"
tool_resources:
  {agent_name}_tool:
    execution_environment:
      type: warehouse
      warehouse: ""
    semantic_view: {semantic_view_fqn}
"""
    raw_conn = session.connection
    raw_conn.cursor().execute(
        f"CREATE OR REPLACE AGENT {agent_fqn} FROM SPECIFICATION $${spec_yaml}$$"
    )
    # Profile (display_name) が無いと DATA_AGENT_RUN が internal error を返す
    profile_json = json.dumps({"display_name": agent_name})
    raw_conn.cursor().execute(f"ALTER AGENT {agent_fqn} SET PROFILE = '{profile_json}'")
    raw_conn.cursor().execute(f"ALTER AGENT {agent_fqn} COMMIT")


# --------------------------------------------------------------------------
# Step 4: Query (test) the Cortex Agent
#   リクエストに "stream": false を含めるとエラーになるため付けない。
# --------------------------------------------------------------------------
def query_agent(agent_fqn, prompt):
    """Call SNOWFLAKE.CORTEX.DATA_AGENT_RUN and return the parsed JSON response."""
    request_body = json.dumps({
        "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
    })
    escaped_body = request_body.replace("\\", "\\\\").replace("'", "''")
    query = (
        f"SELECT SNOWFLAKE.CORTEX.DATA_AGENT_RUN('{agent_fqn}', "
        f"'{escaped_body}') AS RESPONSE"
    )
    result = session.sql(query).collect()
    if result and len(result) > 0:
        return json.loads(result[0]["RESPONSE"])
    return None


# ==========================================================================
# UI
# ==========================================================================
st.title("Auto Cortex Agent Creator")
st.markdown("テーブルを選択して、Semantic View + Cortex Agent を自動作成します。")

# --- Step 1: Select Database / Schema / Tables ---
st.header("1. テーブル選択")

col1, col2 = st.columns(2)
with col1:
    databases = get_databases()
    selected_db = st.selectbox("Database", databases, index=None, placeholder="データベースを選択...")

with col2:
    if selected_db:
        schemas = get_schemas(selected_db)
        selected_schema = st.selectbox("Schema", schemas, index=None, placeholder="スキーマを選択...")
    else:
        selected_schema = st.selectbox("Schema", [], disabled=True, placeholder="先にDBを選択")

selected_tables = []
if selected_db and selected_schema:
    tables = get_tables(selected_db, selected_schema)
    selected_tables = st.multiselect(
        "テーブルを選択（複数可）",
        tables,
        help="Semantic Viewに含めるテーブルを選択してください",
    )

    if selected_tables:
        with st.expander("選択したテーブルのカラム情報", expanded=False):
            for t in selected_tables:
                st.subheader(t)
                cols_df = get_table_columns(selected_db, selected_schema, t)
                st.dataframe(
                    cols_df[["column_name", "data_type"]],
                    use_container_width=True,
                    hide_index=True,
                )

# --- Step 2: Configure names ---
st.header("2. Agent 設定")

col_a, col_b = st.columns(2)
with col_a:
    agent_name = st.text_input("Agent 名", value="AUTO_AGENT", help="作成するAgentの名前（スキーマ内）")
with col_b:
    sv_name = st.text_input("Semantic View 名", value="AUTO_SEMANTIC_VIEW", help="作成するSemantic Viewの名前（スキーマ内）")

target_schema_option = st.radio(
    "作成先スキーマ",
    ["選択したテーブルと同じスキーマ", "別のスキーマを指定"],
    horizontal=True,
)

max_columns = st.slider(
    "Semantic Viewに含める最大カラム数（テーブルごと）",
    min_value=5, max_value=100, value=30,
    help="カラム数が多すぎるとAgentがエラーになる場合があります。30以下を推奨。",
)

if target_schema_option == "別のスキーマを指定":
    tc1, tc2 = st.columns(2)
    with tc1:
        target_db = st.selectbox("作成先DB", databases, key="target_db")
    with tc2:
        if target_db:
            target_schemas = get_schemas(target_db)
            target_schema = st.selectbox("作成先Schema", target_schemas, key="target_schema")
        else:
            target_schema = None
else:
    target_db = selected_db if selected_db else None
    target_schema = selected_schema if selected_schema else None

# --- Step 3: Create ---
st.header("3. 作成実行")

can_create = bool(
    selected_db and selected_schema and selected_tables
    and agent_name and sv_name and target_db and target_schema
)

if st.button("Semantic View + Agent を作成", type="primary", disabled=not can_create):
    sv_fqn = f"{target_db}.{target_schema}.{sv_name}"
    agent_fqn = f"{target_db}.{target_schema}.{agent_name}"

    with st.status("作成中...", expanded=True) as status:
        # Step A: Generate Semantic View spec
        st.write("Semantic View スペック生成中...")
        try:
            spec_yaml = generate_semantic_view_yaml(
                sv_name, selected_db, selected_schema, selected_tables, max_columns
            )
            if spec_yaml is None:
                st.error("Semantic View スペックの生成に失敗しました。")
                st.stop()
            st.write("Semantic View スペック生成完了")
            with st.expander("生成されたYAML", expanded=False):
                st.code(spec_yaml, language="yaml")
        except Exception as e:
            st.error(f"スペック生成エラー: {e}")
            st.stop()

        # Step B: Create Semantic View
        st.write(f"Semantic View 作成中: {sv_fqn}")
        try:
            create_semantic_view(sv_fqn, spec_yaml, target_db, target_schema)
            st.write(f"Semantic View 作成完了: {sv_fqn}")
        except Exception as e:
            st.error(f"Semantic View 作成エラー: {e}")
            st.write("生成されたYAML:")
            st.code(spec_yaml, language="yaml")
            st.stop()

        # Step C: Create Agent
        st.write(f"Cortex Agent 作成中: {agent_fqn}")
        try:
            create_agent(agent_fqn, sv_fqn, agent_name)
            st.write(f"Cortex Agent 作成完了: {agent_fqn}")
        except Exception as e:
            st.error(f"Agent 作成エラー: {e}")
            st.stop()

        status.update(label="作成完了!", state="complete", expanded=False)

    st.success(f"Agent `{agent_fqn}` を作成しました!")
    st.session_state["created_agent_fqn"] = agent_fqn
    st.session_state["created_sv_fqn"] = sv_fqn

# --- Step 4: Test Agent ---
st.header("4. Agent テスト")

test_mode = st.radio(
    "テスト対象",
    ["作成したAgent", "既存のAgentを指定"],
    horizontal=True,
)

agent_fqn_to_test = None
if test_mode == "作成したAgent":
    if "created_agent_fqn" in st.session_state:
        agent_fqn_to_test = st.session_state["created_agent_fqn"]
        st.info(f"テスト対象Agent: `{agent_fqn_to_test}`")
    else:
        st.info("上でAgentを作成すると、ここでテストできます。")
else:
    agent_fqn_to_test = st.text_input(
        "Agent FQN (例: DB.SCHEMA.AGENT_NAME)",
        placeholder="MY_DB.PUBLIC.MY_AGENT",
    )

if agent_fqn_to_test:
    if "chat_messages" not in st.session_state:
        st.session_state.chat_messages = []

    for msg in st.session_state.chat_messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if "sql" in msg:
                with st.expander("実行SQL"):
                    st.code(msg["sql"], language="sql")
            if "data" in msg:
                st.dataframe(msg["data"], use_container_width=True)

    if prompt := st.chat_input("Agentに質問してみてください"):
        st.session_state.chat_messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)

        with st.chat_message("assistant"):
            with st.spinner("回答生成中..."):
                try:
                    response = query_agent(agent_fqn_to_test, prompt)
                    if response:
                        # Error response: {"message": ..., "code": ...}
                        if "message" in response and "code" in response:
                            error_msg = response.get("message", "Unknown error")
                            st.error(f"Agent エラー: {error_msg}")
                            st.session_state.chat_messages.append(
                                {"role": "assistant", "content": f"エラー: {error_msg}"}
                            )
                        else:
                            # Parse v2 schema: single message object with content array
                            answer_text = ""
                            sql_text = ""

                            for item in response.get("content", []):
                                item_type = item.get("type", "")
                                if item_type == "text":
                                    answer_text += item.get("text", "")
                                elif item_type == "tool_result":
                                    tr_content = item.get("tool_result", {}).get("content", [])
                                    if not tr_content:
                                        tr_content = item.get("content", [])
                                    for c in tr_content:
                                        if c.get("type") == "json":
                                            json_data = c.get("json", {})
                                            if "sql" in json_data:
                                                sql_text = json_data["sql"]

                            if answer_text:
                                st.markdown(answer_text)
                            else:
                                st.markdown("(回答テキストなし)")
                                with st.expander("Raw Response"):
                                    st.json(response)

                            msg_entry = {"role": "assistant", "content": answer_text or "(回答テキストなし)"}

                            if sql_text:
                                with st.expander("実行SQL"):
                                    st.code(sql_text, language="sql")
                                msg_entry["sql"] = sql_text
                                try:
                                    result_df = conn.query(sql_text)
                                    st.dataframe(result_df, use_container_width=True)
                                    msg_entry["data"] = result_df
                                except Exception:
                                    pass

                            st.session_state.chat_messages.append(msg_entry)
                    else:
                        st.error("Agentからの応答がありません。")
                        st.session_state.chat_messages.append(
                            {"role": "assistant", "content": "エラー: 応答なし"}
                        )
                except Exception as e:
                    st.error(f"Agent呼び出しエラー: {e}")
                    st.session_state.chat_messages.append(
                        {"role": "assistant", "content": f"エラー: {e}"}
                    )

    if st.button("チャット履歴をクリア"):
        st.session_state.chat_messages = []
        st.rerun()
