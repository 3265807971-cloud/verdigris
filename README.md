# Verdigris（铜绿）

> **面向个人低配服务器（2 核 4G、零本地模型）与前置人工筛选场景的轻量化、模型无关外置长期记忆后端。**

Verdigris 由一个轻量 **LLM 接入网关（Gateway）** 与一个 **混合检索调度引擎（Engine）** 组成。它与聊天客户端、底层大模型完全解耦——任何支持 OpenAI 兼容接口的前端只要指向网关，即可接入长期记忆，并在更换不同大模型时完整保留过往经历。

- 设计理念与记忆架构总结全文：[`docs/philosophy.md`](./docs/philosophy.md)（为什么叫铜绿、为什么保留黑箱、六条设计原则）
- 在线交互式架构图与小白术语词典：**[https://3265807971-cloud.github.io/verdigris/](https://3265807971-cloud.github.io/verdigris/)**（源码位于 [`docs/index.html`](./docs/index.html)）
- 为什么要删掉这些功能：[`docs/design-decisions.md`](./docs/design-decisions.md)
- 刚入门先看概念翻译：[`docs/glossary.md`](./docs/glossary.md)

---

## 核心特性

1. **前置筛选、无损原文、不自动合并**
   主模型在回复末尾通过轻量内联标签 `[记住]内容[/记住]` 触发写入，网关在流尾旁路落盘为纯 Markdown 文件。每次写入只追加新建，绝不自动合并改写原文；命中相似旧卡时仅返回提示，把修改权留给人。
2. **去静态评分、关闭衰减、单开关控制浮现**
   移除 `importance`（重要度）与 `valence / arousal`（情绪两轴）静态数值，关闭时间衰减曲线。仅保留布尔字段 `allow_resurface`，将“值得查证”与“适合日常忽然想起”分开。
3. **低算力高信噪比召回（2 核 4G 零本地模型）**
   后台仅依赖 2 个轻量外部 API（`deepseek-chat` 入口判别 + `bge-m3` 中文语义向量），其余全部为确定性程序规则：三路混合检索（字面 Topic + 向量 + SQLite FTS5 中文分词）+ RRF 名次融合 + 0.60 门槛（严格允许 0 召回）+ 时间元数据规则重排（日期命中 `+0.12` 且免门槛）。
4. **缓存友好的非持久化注入与实战防坑**
   固定人设与常驻长记忆保持在静态前缀逐字节不变，本轮召回卡片（规范化携带**日期 + 《标题》 + 正文**）、门牌与主动浮现全部插入缓存断点之后，本轮用完下轮撤掉。配套**长短句分层查询**（`≥20` 字独立检索防前文带偏，短句才拼上文解指代）与**上下文真在去重**（检查正文是否真在近期消息里，不在则放行重推，避免阅后即焚后追问被吞卡）。
5. **故事线门牌与免工具按需展开**
   跨天经历通过人工策展组成事件组（故事线）。首次命中只注入 `≤300` 字门牌与 1 张代表卡；若模型需要细节，在回复末尾输出 `[展开:组名]`，客户端隐藏该标签，下一轮由系统延迟补齐最多 3 张未读卡——无需重型 MCP 工具链路。
6. **解耦式低频主动浮现**
   独立于普通语义召回的低频通道（冷却 `≥48h`、正常心情、非日期查询、冷门老卡轻加权），附带“合适就提，不合适可忽略”的非强制提示，不做使用回执追踪。

---

## 一、记忆体系架构（概念视角：四层记忆与三种连续性）

在讨论工程组件之前，先把“记忆本身由什么构成”与“客户端/网关等基础设施”分开。Verdigris 面向**单主窗口滑窗制**（可自由切换底层模型，共享同一份长期记忆与近期对话），将完整记忆体系划分为四层：

| 记忆层级 | 对应实现 | 特性 | 维持的连续性 / 意义 |
|---|---|---|---|
| **第一层 · 核心记忆** | 常驻长记忆 + 人设 | 常驻、稳定、可持续精简 | **人格连续性**（我是谁、我们是谁、当前长期共识） |
| **第二层 · 工作记忆** | 单主窗口滑动上下文（最近 50～70 条） | 连续、动态、随时间流动 | **当下连续性**（正在发生的对话、语气与未完结的话题） |
| **第三层 · 情景记忆** | **Verdigris 铜绿** | 持久保存、按需召回与低频浮现 | **共同经历连续性**（曾经一起经历过什么） |
| **第四层 · 外部原始档案** | 完整聊天记录档案室 | 原始保存、不可篡改、人工追溯 | **历史可追溯性**（当时究竟发生了什么） |

```mermaid
flowchart TB
    subgraph HOUSE["客户端 · 日常对话与生活的空间（底层模型可自由切换）"]
        M1["第一层 · 核心记忆（长记忆）<br/>维持人格连续性：长期设定与最新共识"]
        M2["第二层 · 工作记忆（单主窗口最近 50～70 条滑窗）<br/>维持当下连续性：流动的语境与情绪"]
        M3["第三层 · 情景记忆（Verdigris 铜绿）<br/>维持共同经历连续性：筛选后的亲笔回忆与低频浮现"]
        M4["第四层 · 外部原始档案室（由用户保管）<br/>保留历史可追溯性：一字不改的完整原话真源"]
        M1 --- M2 --- M3
        M3 -.- M4
    end
    INFRA["基础设施层：记忆网关（:3003）+ 铜绿引擎（:8000）负责写入、检索、去重与编排协调"]
    HOUSE <--> INFRA
```

- **冲突优先级（当不同层级的记忆打架时）**：决定“此刻如何相处”时，**当下最新表达（工作记忆） > 当前长期共识（核心长记忆） > 过往片段（情景记忆）**，旧卡绝不覆盖新共识；核对“当时究竟说了什么”时，永远以**第四层原始档案室**的原文为准，查不到则坦诚翻不到，不编造。
- **工作记忆与情景记忆的交界协同**：网关里的“长句（`≥20` 字）独立搜 / 短句拼前文解指代”与“上下文真在去重（卡正文真在近期消息里才跳过）”，本质上就是在精细协调第二层工作记忆与第三层铜绿情景记忆的交界，让两层互补而不打架。

---

## 二、系统技术架构（工程视角：请求如何流转）

```mermaid
flowchart TD
    subgraph L1["L1 · 客户端层（任意支持 OpenAI 接口的聊天前端）"]
        A1["常驻核心记忆 / 人设（稳定前缀）"]
        A2["本地原始聊天归档（查证真源）"]
        A3["渲染 [记住] 回执 · 隐藏 [展开] 标签 · 管理浮现开关"]
    end

    subgraph L2["L2 · 记忆网关（gateway/ · Node.js · 0 AI 模型）"]
        B1["多供应商路由 · SSE 原样透传 · 断流续写"]
        B2["长短句查询构建（≥20字独立 / 短句拼前文）· 上下文真在去重"]
        B3["缓存断点后非持久化注入（日期+《标题》+正文，阅后即焚）"]
        B4["流尾协议截获（[记住] 写入 / [展开:组名] 入队）"]
    end

    subgraph LLM["上游主对话模型（可随时切换）"]
        M0["Claude / GPT / Gemini / DeepSeek 等"]
    end

    subgraph L3["L3 · 铜绿检索调度引擎（engine/ · Python）"]
        C1["两级入口闸：短句跳过 + 回忆词强查 + deepseek-chat (temp=0)"]
        C2["三路混合检索 + RRF：字面 + bge-m3 向量 + FTS5 中文分词"]
        C3["0.60 门槛（允许 0 召回, ≤3 张）+ 日期规则重排 + 情境过滤"]
        C4["事件组渐进式披露：≤300 字门牌 + 1 代表卡 → 延迟补 ≤3 张"]
        C5["解耦式低频主动浮现（≥48h 冷却锁 · 冷门轻加权 · 可忽略）"]
    end

    subgraph L4["L4 · 纯文本真源与派生索引存储层"]
        D1["真源：Markdown 原文卡 + 人工策展事件组配置"]
        D2["派生层（随时重建）：日期索引 · FTS5 · 向量缓存 · 冷却状态"]
    end

    L1 -->|"对话请求 + 滑窗原文"| L2
    L2 -->|"SSE 实时回复"| L1
    L2 <-->|"规范化转发 / 流式输出"| LLM
    L2 -->|"/inject · /api/hold"| L3
    L3 -->|"卡片 / 门牌 / 浮现"| L2
    L3 <-->|"读写原文与索引"| L4
```

---

## 仓库目录结构

```text
verdigris/
├── README.md                 # 项目总览、双视角架构与致谢说明
├── LICENSE                   # MIT 开源协议（保留上游 OmbreBrain-folio 版权声明）
├── docs/
│   ├── philosophy.md         # Verdigris 记忆哲学与架构总结全文
│   ├── index.html            # 交互式架构图 + 内置独立小白术语词典（可托管 GitHub Pages）
│   ├── design-decisions.md   # 每项功能删减背后的真实取舍原因
│   ├── glossary.md           # 独立的小白常见专业词汇大白话对照表
│   └── assets/french-noir/   # 高清架构图与术语速查套图
├── examples/                 # 纯虚构脱敏示例（卡片 / 故事线 / 配置模板）
├── gateway/                  # 记忆网关（Node.js，0 本地模型，缓存友好注入与 SSE 透传）
├── engine/                   # 铜绿引擎（Python，两级入口闸 + 三路 RRF + 日期门牌 + 浮现）
└── tests/                    # 纯虚构样例的离线自测脚本
```

---

## 快速开始（Quickstart）

### 1. 启动铜绿引擎（`engine/`，默认 `:8000`）

```bash
cd engine
pip install -r requirements.txt
cp ../examples/config.example.yaml config.yaml

# 生成派生日期与故事线索引（使用 examples/ 纯虚构样例）
python build_date_index.py \
  --cards ../examples/cards \
  --groups ../examples/event-groups.example.yaml \
  --index-dir ./data/index

# 可选：注入外部轻量 API 密钥（不配也可纯本地运行字面 + FTS5 + 日期层）
export VERDIGRIS_RECALL_GATE_API_KEY="sk-..."
export VERDIGRIS_EMBEDDING_API_KEY="sk-..."

python server.py
```

### 2. 启动记忆网关（`gateway/`，默认 `:3003`）

```bash
cd gateway
npm install
cp ../examples/gateway.config.example.json gateway.config.json

export UPSTREAM_BASE_URL="https://api.openai.com/v1"
export UPSTREAM_API_KEY="sk-..."

npm start
```

### 3. 运行离线自测

```bash
python tests/verify_engine.py
node tests/verify_gateway.js
```

---

## 后台算力清单

| 模块 | 模型依赖 | 说明 |
|---|---|---|
| `gateway/` 记忆网关 | **0 模型** | 纯 Node.js，负责路由、缓存友好拼装、去重、SSE 透传、流尾截获 |
| `engine/` 入口闸门卫 | `deepseek-chat` | `temp=0`，1.8s 超时降级；短句与回忆词优先走本地确定性规则 |
| `engine/` 语义检索 | `bge-m3` | 外部 Embedding API，写/改正文异步算卡向量，查询时算问句向量 |
| `engine/` 其余全部环节 | **0 模型** | jieba + FTS5、RRF、日期层、门牌、展开、冷却锁、主动浮现全为纯代码 |

---

## 在线交互式展示页（GitHub Pages）

直接打开 **[https://3265807971-cloud.github.io/verdigris/](https://3265807971-cloud.github.io/verdigris/)**（或本地打开 [`docs/index.html`](./docs/index.html)）即可一站阅读总结全文、交互式架构图与小白术语词典：
- 直达架构总结全文（默认首页）：https://3265807971-cloud.github.io/verdigris/#essay
- 直达记忆体系架构（概念层）：https://3265807971-cloud.github.io/verdigris/#memory
- 直达系统技术架构（工程层）：https://3265807971-cloud.github.io/verdigris/#layers
- 直达单轮闭环图：https://3265807971-cloud.github.io/verdigris/#flow
- 直达设计取舍录：https://3265807971-cloud.github.io/verdigris/#decisions
- 直达小白术语词典：https://3265807971-cloud.github.io/verdigris/#glossary

---

## 上游致谢、灵感来源与许可说明

- **直接上游二改基座（MIT License）**：
  - 鹤见老师的 **Ombre-Brain** 与小圆老师的 [OmbreBrain-folio](https://github.com/ceshihaox-dotcom/OmbreBrain-folio)（`Copyright (c) 2026 P0lar1zzZ`）
  - 本项目核心引擎基于 Ombre-Brain 的“纯 Markdown 卡片 + 外部记忆”轻量基底进行二次重构：重写了三路 RRF + FTS5 中文分词 + 日期元数据索引检索底座，改为只追加无损写入，移除了重要度与 V/A 静态评分及时间衰减，并新增事件组门牌渐进展开与解耦式低频主动浮现。
- **架构思考与社区项目致谢**：
  - 特别感谢 **游游老师（缎带骑士 `@Suisaeki`）** 的 Scarlett 记忆架构带来的思考与启发。
  - 在设计与取舍过程中，我们认真学习并欣赏了社区里多位老师优秀的记忆库项目，在此一并致谢（各家方案各有适用场景与哲学，详见 [`docs/philosophy.md`](./docs/philosophy.md) 第六章）：
    - 比比梦老师的 [amber-heart-memory](https://github.com/lixiaomeng-eng/amber-heart-memory)
    - KK 老师的 [Callback_DLC](https://github.com/KKarsyline/Callback_DLC)
    - 卡卡老师的 [Resurface](https://github.com/lilysttail/Resurface)
    - 池又雨老师的 [Serein](https://github.com/Yinglianchun/Serein)
    - Gwen 的 [mote](https://github.com/Gwendolenmave/mote)
- **开源协议**：本仓库采用 **MIT License**，完整保留上游 MIT 版权声明，详见 [`LICENSE`](./LICENSE)。
- 本项目源于个人轻量自部署场景的实践沉淀，不同记忆架构各有适用前提，欢迎按需参考、裁剪与二次改造。
