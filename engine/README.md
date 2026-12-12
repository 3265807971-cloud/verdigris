# Verdigris Memory Engine（铜绿检索调度引擎）

基于上游 [OmbreBrain-folio](https://github.com/ceshihaox-dotcom/OmbreBrain-folio)（MIT）二次重构并精简脱敏的 Python 记忆引擎（默认监听 `127.0.0.1:8000`）。

## 核心职责（外部仅 2 个轻量 API，本机 0 模型推理）
- **两级召回入口闸**（`recall_gate.py`）：`≤12` 字纯寒暄/短感叹本地跳过 + 明确回忆词本地强触发 + `deepseek-chat`（`temperature=0.0`，`1.8s` 超时 fail-open 降级）
- **三路混合检索与 RRF 融合**（`server.py` / `bucket_manager.py` / `fts_index.py` / `embedding_engine.py`）：字面 Topic + `bge-m3` 语义向量 + SQLite FTS5 中文分词（`jieba`）→ RRF 融合
- **规则重排与过滤**：相关性门槛 `0.60`（严格允许 0 召回，Top-3）、日期索引命中 `+0.12` 且免门槛、卡名精确点名 `+0.40`、低落/生气时过滤指定标签
- **事件组（故事线）渐进式披露**（`date_layer.py` / `build_date_index.py`）：命中注入 `≤300` 字门牌 + 1 张代表卡，支持 `[展开:group_id]` 延迟分页补卡
- **解耦式低频主动浮现**：`≥48h` 并发冷却锁、季节与冷门老卡轻微加权、仅抽取 `allow_resurface=true` 卡片，无使用回执
- **只追加无损写入**：`/api/hold` 永远新建原文卡，撞重仅提示不合并；`/api/trace` 更新正文并异步重算向量

## 快速启动

```bash
cd engine
pip install -r requirements.txt

# 1. 复制配置示例并按需修改路径（可用 examples/ 里的纯虚构卡先跑通）
cp ../examples/config.example.yaml config.yaml

# 2. 生成派生日期与故事线索引（随时可重建，不改写原始 Markdown 卡）
python build_date_index.py \
  --cards ../examples/cards \
  --groups ../examples/event-groups.example.yaml \
  --index-dir ./data/index

# 3. 通过环境变量注入外部轻量 API 密钥（可选；不配密钥也可纯本地跑通字面+FTS5+日期层）
export VERDIGRIS_RECALL_GATE_API_KEY="sk-..."
export VERDIGRIS_EMBEDDING_API_KEY="sk-..."

# 4. 启动引擎
python server.py
```

## 常用环境变量

| 环境变量 | 说明 | 默认值 |
|---|---|---|
| `VERDIGRIS_CONFIG` | YAML 配置文件路径 | `./config.yaml` |
| `VERDIGRIS_HOST` / `VERDIGRIS_PORT` | 监听地址与端口 | `127.0.0.1` / `8000` |
| `VERDIGRIS_CARDS_DIR` | Markdown 原文卡目录 | 配置中的 `storage.cards_dir` |
| `VERDIGRIS_INDEX_DIR` | 派生日期与故事线索引目录 | 配置中的 `storage.derived_index_dir` |
| `VERDIGRIS_STATE_DIR` | 派生 FTS5 / 向量库 / 浮现冷却状态目录 | 配置中的 `storage.state_dir` |
| `VERDIGRIS_RECALL_GATE_API_KEY` | 召回门卫 API Key（兼容 `DEEPSEEK_API_KEY`） | 空（自动降级本地规则） |
| `VERDIGRIS_EMBEDDING_API_KEY` | 语义向量 API Key（兼容 `SILICONFLOW_API_KEY`） | 空（自动降级字面+FTS5） |

## 主要接口
- `GET /health` — 健康检查
- `GET /inject?q=...&raw_q=...&max=3&debug=1` — 网关调用的主召回接口（支持 `expand` / `expand_offset` / `ctx`）
- `POST /api/hold` — 追加新建单张原文卡（含完全相同防重与相似卡提醒）
- `POST /api/trace` — 修改卡片元数据/正文（改正文自动后台重算向量）
- `GET/POST /api/cards`、`PUT/DELETE /api/cards/{id}` — 卡片基础 CRUD
- `POST /api/rebuild-index` — 一键重建派生日期索引与 FTS5 索引
- MCP 工具：`hold`、`trace`
