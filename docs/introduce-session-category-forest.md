# 会话分类森林：数百会话的导航、聚类与自动维护

> 玲珑 Agent Service 的会话数据随使用持续增长。会话分类森林是为它们自动维护的导航系统：单一数据文件 `chat_data/tree.json` 同时承载**主题、工作区、标签、终端、会话历史**五种检索入口。主题树由聚类 + LLM 命名产生，标签是人工多值标注，其余根按确定性事实组织，并与主题树保持严格的挂载一致性。实现集中在 `runtime/category_tree_builder.py`（构建/刷新）、`runtime/session_manager.py`（增量挂载）与 `runtime/label_store.py`（标签聚合），当前森林版本 TREE_VERSION=10：工作区目录节点按 **规范化环境+工作区复合键** （`environment||workspace`）承载，小工作区按全局动态阈值直挂会话 id。

---

## 一、为什么是森林而不是树

会话的检索意图天然是复数的："我上次解决过什么问题"按主题找，"这个目录里发生过哪些对话"按工作区找，"这个会话跑在哪台机器"按环境找，"上个月干了什么"按时间找。单一语义聚类树无法同时满足四类入口，也不应该满足。森林模型即：同一批会话挂到多个根下，每个根按自己的逻辑组织。

森林五根（根 id 固定为 1/2/6/3/5）：

| 根 | 节点类型 | 组织逻辑 | 变化方式 |
|---|---|---|---|
| 主题 (1) | `category` | TF-IDF + KMeans 递归聚类，LLM 命名 | 仅重建 / 分类操作 |
| 工作区 (2) | `environment` → `workspace` | 按会话 `meta.workspace` 分目录，上层是执行环境层；目录节点下挂主题树的**按工作区筛选副本**，副本再按末级门槛做**分类合并** | 随事实增量补挂 |
| 标签 (6) | `label` | 会话携带 0..n 个标签，节点按会话数降序；标签来自 index.json 条目 `labels` | 随标签编辑同步（`set_session_labels`） |
| 终端 (3) | `terminal_environment` → `terminal_layer` | 环境层 = 会话 `meta.remote_env` ∪ `remote_envs.json` 注册表；子层用户自配置 | 注册表与用户配置驱动 |
| 会话历史 (5) | `month`（YYYYMM） | 按 `created_at` 分组倒序，月内按最近活动倒序 | 新会话即追加 |

末级节点点开后的会话列表（`GET /v1/sessions?category=…` → `list_sessions_by_category`）四个模式共用一套排序：按最终会话时间（`last_inference_at`，缺失退回 `created_at`，两者都没有落末尾）倒序，时间相同沿用 tree.json 里的挂载顺序。主题、工作区、标签只是筛选维度，进到哪个类别都先看最近活动过的会话；早期版本曾给主题/工作区叶子单独用过标题字母序，同一个侧栏里两种语义会打架，现已统一。

除嵌套 talk_to 子会话（沿父会话继承分类，不单独参与聚类）外，每个会话恰好属于一个主题末级，同时出现在对应的工作区目录与月份节点下——主题、工作区、历史三根共享同一会话 id 集合。标签根是唯一的例外：它承载人工多值关系，一个会话可携带多个标签、也可以没有标签，不参与单分类不变量。

---

## 二、单分类不变量

每个会话在主题子树中最多属于一个末级分类。这条不变量是多分类实验后的结论：曾允许一个会话挂多个分类，结果是 membership 边膨胀、"所属目录"菜单出现歧义，目录失去定位价值。

实现三处收口：

- 构建器 `validate()` 检测到重复 membership 即拒绝写出 tree.json；
- `attach_session_to_category()` 是**移动语义**——先挂入目标末级，再从其他末级移除，并剪除因此变空的分类及祖先；
- fork / talk_to 派生会话经 `inherit_categories()` 继承父会话的唯一分类。
- 标签同理：`on_session_forked` 把父会话的 `labels` 继承给衍生会话（index.json 落盘后
  同步 tree.json 标签根挂载，fork 响应回带 `labels`，侧边栏据此把这一行就地插进当前
  标签列表），否则分叉出去的会话悄悄丢了标签，标签列表越用越薄。两样不复制：`flag`
  是这条会话自己的状态；`source_labels` 记的是"从哪个标签节点发起"，衍生的来源是
  那条会话而不是某个标签。

---

## 三、聚类流水线（主题根）

`runtime/category_tree_builder.py` 是运行时模块：sklearn/numpy 经 `importlib` 动态导入，缺失时退化为纯 Python k-means，满足运行时目录零第三方依赖的静态检查。

**1. 文档装配与信号加权。** 每个会话的聚类文本按重复次数表达权重：

```
doc = 改动文件路径 ×16 + workspace ×3 + 标题 ×2 + 用户正文 ×2 + assistant 正文 ×1（截断）
```

改动文件取自该会话 file_journals manifest（每会话上限 60 条，绝对路径按 workspace 原分隔符风格拼接，Windows 反斜杠保留）；`meta.workspace` 缺失时回退到 manifest 中最常见 workspace。文件权重 16 是实测拐点：权重再往上就退化为文件集合精确匹配，分支碎片化，指标反降。

**2. 切分与向量化。** 中文 2/3-gram 与英文标识符、路径段混合作词，TF-IDF + L2 归一化。嵌套 talk_to 会话与 system/tool 消息不参与，防内部代理会话污染语料。

**3. 节点内公共词抑制。** 节点内文档频率 >35% 的词在分裂前屏蔽（保底保留 40 个特征列），随后按行重新 L2 归一化。动机：同一节点下的会话天然共享领域词（agents、runtime 等），它们是共同背景而非区分信号；不屏蔽时 KMeans 只能沿噪声维度切刀，会切出一串同一泛词打头的并列分类。参数经 `SESSION_TREE_DF_MASK_RATIO` 可调。

**4. K 选择与递归分裂。** 候选 K 在区间内取样（每轮至多 5 点），silhouette 仅用于候选间相对择优，**不设绝对门槛**——本类会话语料的 cosine silhouette 天然只有 0.02 量级，绝对分数门槛会误杀全部分裂，使树退化为顺序分块。末级容量随语料量动态增长：`max(2, ⌊5·log₂N⌋)`；此前固定 10 条会把会话切成大量碎块，改成动态阈值后末级数明显收敛、语义更完整。同一门槛反向驱动**分类合并**（collapse_small_category_subtrees）：工作区目录往往只分到主题树的一小片，若某分类子树的会话总数不超过门槛，整棵子树就地收拢到该分类直挂会话——几个会话不必穿透与主题树同深的层级。合并不跨兄弟、不改变节点 id 与名称，收拢到子树总数不超过门槛的最高分类为止。

**5. 两次合并守边界。** 小于 `min_child = max(3, ⌈max_leaf/5⌉)` 的小簇并入质心最相近且合并后不超容的兄弟簇，无法安全合并的孤立小簇保留不硬并；兄弟簇质心余弦相似度 >0.62（`SESSION_TREE_SIBLING_SIM_MAX`）视为同一主题，合并后继续递归。前者消碎叶，后者消同层重复主题。

---

## 四、命名：兄弟对比式命名 + 熔断

聚类完成后，按**同层兄弟组**（而非逐分类）各调用一次 `SUMMARY_MODEL`：prompt 同时给出各组素材，要求返回 JSON 格式的互斥名称与可选 merges；仅当合并对象是末级兄弟且合并后不超容量才执行合并，响应不可解析时回退逐组命名。对比命名是治"名称趋同"的关键——逐分类独立命名时，LLM 看不到兄弟，同层几个分类会各自叫出同一个名字。

命名素材每个末级最多抽 12 个会话，每条含标题、首条用户消息、常见工作区、共享改动文件，使名称能携带项目与文件领域信息。内部节点由其子分类名命名，父级最多 4 个命名任务并发。

LLM 不可用时回退高频词命名，并用中文 n-gram 重叠拼接相邻词（重叠 ≥2 字直接恢复完整词；仅重叠 1 字时要求拼接结果本身存在于候选词，避免"件管理"式伪词）。命名连续失败 3 次触发熔断：后续命名直接采用回退名称，不再拖累外部服务故障期间的重建；一次成功即清零计数。

---

## 五、增量维护：所有路径共用一个漏斗

分类树不是一次性构建物——会话每天都在产生和删除。一致性规则：**无论自动还是手动，挂载走同一个漏斗**，这是用户明确要求并经测试钉死的契约。

- **新会话创建**：`on_session_created` 立即调用 `ensure_session_facts()`——工作区目录与月份节点即时上树，不依赖 LLM 标题或主题分类。
- **轮末自动压缩**与**手动"重新生成概要和记忆"**：最终都到达 `session_manager.update_index(generate_title=True, compression_updated=True)` → 标题生成 → `attach_session_to_category()`（主题单分类移动）→ `_apply_session_facts()`。后者是事实根的唯一入口：补工作区目录、补月份、把工作区副本中的"未分类"会话迁移到主题镜像路径（`_mirror_category_in_workspace`）。
- **会话删除与搬移**：`remove_session_from_tree()` 剪除空分类后与 `attach_session_to_category()` 挂载后都跑分类合并——删除使子树变小，低于门槛的链随即收拢；镜像副本被深挂载重新拆深后，合并步也会再次收拢（`_collapse_category_copies`，与构建期同一门槛同一函数）。
- **标签编辑**：`set_session_labels()` 整组替换 index.json 的 `labels`（前后端同一套分隔符语义：半/全角逗号与空白），`_sync_tree_labels()` 随即在标签根增删挂载；`_apply_session_facts()` 按 index 已有标签增量补挂，保证自动压缩与手动重生的挂载一致。
- **会话删除**：`remove_session_from_tree()` 从所有末级移除、剪除空分类并重算祖先计数；结构性根（终端、标签、历史）即使空也保留。

契约内容写在 `_apply_session_facts` 的 docstring 中，由 `tests/runtime/test_session_fact_roots.py` 强制：

1. **按根类型的不变量测试**——主题根中的每个会话必须同时出现在所有非终端根下。新增任何分类体系/森林根时，若挂载路径忘记补挂，测试直接失败。
2. **自动/手动等价测试**——同一会话分别经轮末自动压缩与手动重生成两条路径处理后，主题 leaf 路径、工作区副本路径、月份成员必须逐项相等。

今后新增分类体系的标准动作：在 `_apply_session_facts` 登记增量补挂逻辑，在不变量测试的根类型清单中登记新根类型。

---

## 六、接口与运维

**在线接口**

- `GET /v1/sessions/tree`：tree.json 缺失或版本低于 `TREE_VERSION` 且会话数 >5 时，经守护线程后台构建并返回 `building: true`，前端每 10 秒轮询直至完成；失败进入 30 秒冷却。
- 版本兼容口径：**服务进程不重启，磁盘上的树就还是旧版本形状**（例如 v9 的工作区节点只有 `workspace`，没有 `workspace_key`/`environment_id`）。前端一律「缺什么从别处补，补不出就不做」：目录节点的环境取外层环境容器的 `environment`（绝不把缺失字段当成 local，否则远端目录会被当成本地目录、聚合与新建会话都会落错地方）；「这个环境还能不能路由」用终端根的孩子来断定——那一批节点就是 `remote_envs.json` 注册表本身（`env_id` 即可路由的原始 id）。登记表里有就带着它的 id 发起，没有就让聚合接口的 `target.environment_exists=false` 明确报错。
- `GET /v1/sessions?category=<id 链>`：按路径分页取会话。主题根与任意工作区目录下的分类副本都可查询，各副本按自身路径独立寻址，互不改写。
- `POST /v1/sessions/tree/terminal/layer{,/update,/remove}`：终端嵌套层增改删，详见 `docs/introduce-exec_cli-tool.md`。
- 标签：`POST /v1/sessions/{id}/labels` 整组替换会话标签；`POST /v1/sessions/labels/summarize` 生成标签聚合（概要/记忆/众数配置），落盘 `DATA_DIR/labels/<标签>.json`；`GET /v1/sessions/labels?label=` 读取聚合文档。`generate-title` 接受可选 `labels` 列表，与标题正交。
- 工作区聚合：`POST /v1/sessions/workspaces/summarize` 按 `environment`+`workspace`（或 `workspace_key`）生成工作区聚合（概要/记忆/众数配置），落盘 `DATA_DIR/workspace_docs/<安全名+键摘要>.json`；`GET /v1/sessions/workspaces?workspace_key=`（或 `environment`+`workspace`）读取聚合文档、**实时成员**与 `target`（`remote_env_id`/`environment_exists`），成员漂移时返回 `stale: true`，不自动重写。**POST 的回执同样回读成这份实时视图**（`doc.found`/`doc.target`/`doc.stale`…）而不是刚落盘的文档本身："发起新会话"会在同一次点击里先补生成聚合、再拿节点身份，只回文档就没有 `target`，调用方会把"缺字段"当成"环境已注销"，把仍在 `remote_envs.json` 登记表里的远端环境误报成失效。工作区根上带 `default_workspace_key`（`local||<默认工作区>`，取数时优先取标记为 `workspace_source=process_default` 的那条会话，否则回落到进程级默认目录）——前端拿它做「空 workspace 归并到哪个目录」的**权威值**，不各自猜。增量挂载时环境容器与目录节点的 `environment_id` 由 `category_tree_builder.environment_id_for_key` 从 `remote_envs.json` 解析（只认登记表，解析不到就留空占位，绝不编造一个看似可用的 id），已有空占位的节点在注册表能解析时幂等回填。
**标签聚合（`runtime/label_store.py`）**：合并该标签全部会话的 summary/memory（未生成者取对话首尾摘录），语料规模按 SUMMARY 模型上下文定量（口径见下一段），交 SUMMARY 模型产出统一概要/记忆；配置取执行环境、工作区、模型、工具、AI代理在各会话中出现次数的众数。前端"生成新会话"把聚合概要/记忆按 system 消息写入 ChatPage（等同提示词模板"作为系统提示词"），并套用众数配置。
**聚合语料的定量口径（标签与工作区共用 `runtime/aggregate_material.py`）**：聚合概要/记忆
的语料**不写死字符数**，而是照会话上下文压缩那套尺子算（`context_manager` 的公开别名
`compression_prompt_budget` / `truncate_to_token_budget`）：

- **预算**：SUMMARY 模型（注册表 label=`summary`）的窗口取 `max_context` 与端点实测窗口（`get_context_window_observation`：被端点以窗口不足拒过一次就按它记，只会更严不会更宽）里更小的那个，再减去压缩同款的单次成功
  输出预留 16 384，再除以该模型**实测**的"估算→实际"系数（`_prompt_token_factors`，压缩在
  196 608 token 会话上实测估算 179 454）；窗口未知回退默认 32 000 token，窗口再小也保底
  1 024。先估算 prompt 骨架，语料预算 = 预算 − 骨架。
- **装配顺序**：成员按**最终会话时间**（`last_inference_at`）倒序；先装已生成 `summary.md`
  + `memory.md` 的，预算没用完再按同一顺序补 `conversation.json` 首尾摘录（压缩同一个
  头尾 helper，块级 2 200 token 量级）；到上限即停。当前块装不下时按剩余预算头尾截断，
  之后的成员直接不装——不再"每个都塞一点、每块都被砍半"。
- **账本落盘**：`aggregate.{budget_source, raw_budget_tokens, overhead_tokens, budget_tokens,
  material_tokens, material_chars, covered_count/covered_session_ids, omitted_count/
  omitted_session_ids, sessions_with_docs, sessions_from_excerpts, truncated_blocks}`；
  语料开头一行写明"N 个成员中纳入 M 个、其余因预算未纳入"，prompt 里的范围说法同步降级，
  模型不会替没喂进去的会话背书。
- **为什么必须这么改**：旧的"单会话 6 000 字、总语料 60 000 字"在 446 会话的工作区上拼出
  1 605 911 字符再砍到 60 000，只喂进两成成员，而文档里仍写着 446 个成员。线上试算（本地
  `/cc/agents` 447 个成员、192K summary 模型）：语料预算 179 894 token，实装 100 个会话
  561 876 字符，省略 347 个显式记账，装配 1.0s。
- **LLM 失败不许把整份语料当概要返回**：这份聚合文档会被"发起新会话"当作 system 注入，
  一次失败就给新会话灌十万 token 级上下文（且没有降级标记）。现在退化摘要封顶 2 000 token
  并记 `aggregate.degraded: true`。


**工作区聚合（`runtime/workspace_store.py`）**：身份是规范化复合键 `environment||workspace`——同一 `workspace` 路径在不同环境下是两个互不相干的节点/文档（与标签按标签名聚合不同）。素材与众数配置复用标签聚合的实现（`label_store.summarize_material` / `aggregate_config`），但众数里的 `workspace`/`remote_env_id` 会被选中节点自身覆盖：**用户选中的节点是强制目标，优先于聚合众数配置**；非本地环境必须能在 `remote_envs.json` 解析出 id，否则 `target.environment_exists=false`，调用方必须报错而不是降级到本地。会话创建时若请求带 `workspace_origin`（复合键，放在 system 消息里由 `system_context.workspace_origin_of` 提取，或 `body.workspace_origin`），它独立写入 index 的 `workspace_origin` 字段，绝不进入 `source_labels`；该键若指向已注册环境，会**强制**本次推理的 `remote_env`/`workspace`（未注册环境直接 400）。
**CLI**（独立进程，无需重启服务）

```bash
python -m runtime.category_tree_builder --chats-dir chat_data   # 完整构建，回退命名
  --llm                      # 启用 SUMMARY 模型命名
  --refresh-facts            # 保留主题子树与既有命名，重建工作区/终端/历史事实根并归一化分类合并
  --classify-missing --llm   # 为未挂载会话用 SUMMARY 模型选既有末级分类，顺带补标题
  --dry-run                  # 只打印不写
  --force / --max-leaf-size N / --min-sessions N / --seed N
```

两个常见运维场景：升级森林版本后跑一次 `--refresh-facts`，既有 LLM 分类与命名原样保留，只补事实根；服务进程与 tree.json 脱节（旧进程挂载的会话缺工作区/历史条目）时，跑一次 `--refresh-facts` 或 `--classify-missing --llm` 即可批量补齐。

调参环境变量：`SESSION_TREE_DF_MASK_RATIO`（默认 0.35）、`SESSION_TREE_SIBLING_SIM_MAX`（默认 0.62）。

---

## 七、前端形态

侧栏顶部是一行模式图标（最近会话 / 主题 / 历史 / 工作区 / 标签）加独立靠右的终端入口，共用同一个树面板，不存在四根争抢树框高度；树中隐藏包裹根、直接显示顶层分类。最近会话不再是树根，而是会话 API 的整体分页列表（无条数上限）。工作区节点的子树展示该目录下的主题分类副本——只保留含目标会话的分支，未分类会话落"未分类"兜底节点。会话右键"所属目录"列出该会话在所有根下的完整路径，点击即切换到对应模式、展开祖先、选中末级并滚动到原会话。会话菜单的"设置标题与标签"在标题输入框下提供标签输入框；标签节点右键有三项：生成概要和记忆（🧩）、发起新会话（✨）、重命名。**工作区目录节点右键用的是同一套菜单**（同样两个图标、同两条措辞、同一条状态行）：也是「生成概要和记忆 / 发起新会话」两项，扁平形态（目录下直接挂会话 id）与仍有主题分类副本的目录都支持；工作区根与环境容器不是「一个目录」，不出现该菜单（身份不明确就不猜路径）。发起的新会话把**节点指定的环境 + workspace** 当强制目标（聚合众数只补 model/agent/tool，不得改写环境/工作区），并把复合键作为 `workspace_origin` 随创建请求发出：它单独落 index.json 的 `workspace_origin` 字段，不进 `labels`/`source_labels`；节点环境已注销时前端直接报「执行环境已不在登记表里」，不发起、不静默降级到本地。会话页顶栏也要**跟着节点把这套设置摆好**：执行环境选择器指向节点所在的环境，工作区目录（那条 📁）指向节点那条路径。草稿还没有 sessionId，`rememberSessionWorkspace` 记不到它头上，所以 ChatPage 把"这次被指名的目录"单独记成草稿的工作区；否则页面挂载时的 `/v1/env` 刷新（与「发起新会话」effect 同时起跑）会认为"没人选过工作区"，把它顶回母端 `AGENTS_WORKSPACE` —— 顶栏的 📁 直接消失，首条消息还会把母端默认目录写进 `meta.workspace`，会话从第一条就跑错目录。

**即时挂载（`web/src/lib/session-mount.js`）**：新建 / 派生 / 已打开的旧会话再开一轮时，前端当场按后端 `session_manager._apply_session_facts` 的同一套规则算归属，把这一行补进「工作区目录」与「按创建月份的历史」两棵已加载的树、当前行与已加载的列表缓存（含成员计数），**不为归属额外请求后端**。输入都来自这一页已有的东西：本轮请求参数、会话 meta（`session-env-registry`）、创建/派生事件与 SSE 字段、列表行里的 created_at、树事实。需要新建月份节点、目录节点甚至补环境层级时也按后端的稳定 id 规则（同级最大 id+1）建。月份用创建时间真源优先（`created_at`），sid 仅在符合 `YYMMDD_HHmmss` 时作格式备用，拿不到就不挂月份、绝不猜当前时间——老会话再跑一轮回到自己那个月份的最前，不会被搬到当前月份。跨环境同路径是两条独立成员关系；本地空 workspace 归并到工作区根上的权威 `default_workspace_key`。搜索状态只改缓存、不改当前搜索结果（不命中不污染），recent 缓存不被搜索条件阻断；晚到的旧列表快照不能抹掉本地刚挂载的行（按挂载时刻 vs 请求发起时刻判定）。主题分类的挂载仍等摘要分类，工作区目录下的主题子节点不凭空猜分类，但目录本身的成员与列表即时一致。

---

*本文由 **Coder**（编程大师(本地)）在玲珑 Agent Service 中生成。2026年11月19日*
