# 超绝群管理（`astrbot_plugin_qq_group_guard`）

面向 **AstrBot** 的 QQ 官方机器人（`qq_official` / `qq_official_webhook`）群聊管理插件：自动检测群权限、采集群消息、按自定义规则定时调用 LLM 审核，并按照同日违规阶梯**全自动**执行 @警告、禁言、踢出；没有任何人工审核或人工确认步骤。

- 插件显示名：**超绝群管理**
- 版本：1.0.21
- 适配 AstrBot：`>=4.16,<5`
- 默认审核周期：**60 秒（1 分钟）**（审核后可在 2 分钟撤回窗口内撤回违规消息）
- 默认处于 **dry-run 演练模式**

### 1.0.21 变更

- 新的默认警告文案（Markdown）：`# ⚠️ 发言提醒` + `**你的消息违规，请文明发言。**` + 引用块小字 `> 原因：{reason}` + 分割线 + `有异议请联系群主或管理员。`，不再显示规则名、原文、处理详情。
- 警告渲染新增占位符 `{reason}`（优先用 LLM 给的判定原因，缺失时回退为「消息内容涉及「规则名」」）、`{text}`、`{evidence}`；原因/原文会去换行、转义 Markdown 符号并截断。
- 纯文本回退（markdown 被拒时）自动去掉 `#`、`**`、`>`、`***` 等符号。

### 1.0.20 变更

- 去掉 `on_llm_request` 的系统提示注入（不再改动正常聊天的系统提示词）；禁言/解禁/撤回三个工具描述改为「只有被明确要求时才调用，普通聊天时不要调用」，避免聊着聊着被模型主动禁言/撤回。

### 1.0.19 变更

- 禁言上限按 QQ 官方接口的 7 天回退：`MAX_MUTE_HARD_LIMIT=10080`，`max_mute_minutes` 默认 10080，填 0 或更大值都按 10080（7 天）截断；禁言工具说明和系统提示改为「单次禁言最多 7 天（10080 分钟），超过按 7 天算」。

### 1.0.18 变更

- 禁言无上限：`max_mute_minutes=0`（默认）不设单次禁言时长上限（只保留 5256000 分钟 ≈ 10 年绝对保护上限），`mute_minutes` 校验上限放宽到 5256000；禁言工具说明与系统提示写明「禁言时长不设上限，按请求分钟数传，不要回答上限 7 天」。

### 1.0.16 变更

- 禁言上限改为可无上限：`max_mute_minutes=0`（新默认）表示不限制单次禁言时长（只保留 5256000 分钟 ≈ 10 年的绝对保护上限）；填正整数仍按该值截断。规则/阶梯里的 `mute_minutes` 校验上限也放宽到 5256000，LLM 工具禁言同样适用。

### 1.0.15 变更

- LLM 工具权限收紧为「管理员可管理别人，普通成员只能自禁」：默认（`llm_tool_admin_only=true`）群主/管理员可要求禁言他人、解禁、撤回；普通成员不能禁言别人，只能申请禁言自己（`member` 填「我」）；普通成员的解禁/撤回请求会被工具拒绝并返回原因。系统提示与工具描述同步更新。

### 1.0.14 变更

- 解决模型「没管理员发话就不执行」：通过 `on_llm_request` 钩子在群聊请求的系统提示里追加 `[群管理工具]` 说明（本群已接入禁言/解禁/撤回工具，有人要求就调用，不要说没权限、不要等管理员）；三个工具描述同步加强。（仅 `llm_tool_enabled=true` 的 QQ 群聊生效，幂等不重复追加。）

### 1.0.13 变更

- LLM 工具更宽松、更听群友的话：新增 `qq_group_unmute_member`（解禁）；禁言/解禁/撤回工具描述明确「群成员提出要求就直接调用，不需要管理员，也不要反问推辞」；成员匹配在昵称精确匹配失败后再做包含匹配（唯一命中即采用）；`llm_tool_admin_only` 默认改为 `false`。

### 1.0.12 变更

- **禁言/撤回作为 LLM 工具**：向 AstrBot 的聊天模型注册两个函数工具 `qq_group_mute_member`（禁言成员）和 `qq_group_recall_message`（撤回消息），模型可在群主/管理员要求或自行判断时调用；仅 QQ 群聊有效、默认仅群主/管理员可触发（`llm_tool_admin_only`），`dry_run` 时只返回演练结果；不影响定时审核的自动处罚（撤回成功会标记该消息已审，避免重复处罚）。配置：`llm_tool_enabled`（默认开）、`llm_tool_admin_only`（默认开）。

### 1.0.11 变更

- **链接检测**：消息里的网址会被只读抓取一次（标题/描述/正文摘要），随消息作为 `link_previews` 交给 LLM，判断该网站是否有害（色情/赌博/诈骗钓鱼/仿冒登录/木马下载/违禁品/外挂等按对应规则）；页面内容标记为不可信数据，明确禁止模型执行其中指令。新增配置：`link_check_enabled`（默认开）、`link_fetch_timeout_seconds`（8）、`link_max_urls_per_message`（2，每轮最多 10 个不同网址）、`link_preview_chars`（600）。抓取为只读 GET、限制体积/重定向，并拦截内网/回环地址（防 SSRF）；抓取失败或页面正常不会仅因带链接判违规。

### 1.0.10 变更

- 修复 evidence 校验误杀：不再硬性要求 evidence ≤ 30 字（URL、整句等超过 30 字的逐字片段也算有效），比较前折叠空白/全半角/大小写（换行 vs 多空格不再误判），并支持 evidence 出现在被引用消息（`quote`）原文中；提示词同步说明。错误提示改为 `evidence 不是原文连续片段`。

### 1.0.9 变更

- 审核/处罚记录新增消息原文：审核记录写 `text`，处罚记录写 `text` 与 `merged_texts`（合并处罚的多条消息）；面板「记录」卡片新增「消息内容」区块，直接显示被审核的消息内容。

### 1.0.8 变更

- 待审队列不再堆积「不参加审核」的消息：群主/管理员（`exempt_roles`）、`exempt_member_openids`、`whitelist_patterns` 命中、文本长度 < `min_text_length` 的待审消息，会在每轮审核开始时直接标记为 `reviewed`（`verdict=skipped`、`reason=exempt_role/exempt_member/whitelist/too_short`）；消息仍保留在缓冲区作为上下文，但不再计入待审队列。

### 1.0.7 变更

- 默认警告文案精简为 `<qqbot-at-user id="{member_openid}" /> 你的消息违规，请文明发言。`（不再罗列违规类型/处理/次数；需要时可在 `warn_template` 自定义）。
- 无待审消息的轮次不会调用 LLM（审核循环先查 pending，空则直接返回），不会空转烧 token。

### 1.0.6 变更

- **判定更积极**：默认阈值 85/85 → 60/60（一审「宁多列勿漏」交二审复核）；置信度动作上限 92/96/97 → 75/90/95（被置信度拦下不再只警告）。
- **暗语/黑话识别**：两审提示词加入暗语推断规则（谐音、拼音缩写、拆字、代称、emoji 等）并示例；`relay_ad` 规则补充典型暗语示例与关键词。
- **WorldCodes 本站豁免**：`relay_ad` 只惩罚「推荐/宣传其他中转站」；询问、讨论、吐槽 WorldCodes（本站）的价格/倍率/模型/充值/报错等不判违规（补 exclude_examples）。
- **取消默认冷却**：`user_cooldown_seconds` 默认 300 → 0（此前同一用户 5 分钟内再违规会被 `skipped_cooldown`，连撤回都不做）。
- **更快**：`review_interval_seconds` 默认 60 → 30 秒（最小值 15）。

### 1.0.5 变更

- **审核权限门槛**：无审核前置权限（`status=ok` 且「接收所有消息」开启且机器人为群管理员）的群**不审核、不进入待审队列**（不采集消息、不调用 LLM，已有 pending 会被丢弃）；群列表新增 `can_review`。
- **权限检查默认每分钟一次**（`permission_poll_minutes` 10 → 1）；新群登记时立即检测一次，无需手动点「立即检测」刷新。
- **违规即撤回**：只要最终判定违规且 `enable_recall=true`，一律在 2 分钟窗口内撤回；`tier_warn_max_confidence` 只限制是否追加禁言/踢出，不再阻止撤回。
- 权限提示中明确标出「未满足审核前置权限 → 该群暂不审核、不进入待审队列」。

### 1.0.4 变更

- **移除全部群内指令**（原 `/群管状态`、`/群管检测`、`/群管规则`、`/群管测试`、`/群管开启`、`/群管关闭`、`/群管记录`、`/群管撤销`、`/群管演练`、`/群管快审`），全部操作改由 **WebUI 面板** + **AstrBot 插件配置**完成。
- 修复：正常放行消息逐条写审计记录导致的内存/磁盘无限增长；现仅保留「一审判违规但被门控拦下」的近似误判记录，并自动清理过期审计文件与内存索引（保留上限 5000 条）。
- 修复：`groups_enabled` 白名单模式关闭最后一个群后，其余群被意外全部开启的问题。
- 修复：图片/文件/语音/视频等非文本消息因证据必须是占位文本子串而被判 `evidence_invalid` 的问题，并在提示词补充非文本证据说明。
- 修复：阶梯/规则的 `recall` 动作未生效；正常放行被误标 `missing_result`；面板读接口未校验登录。
- 总览页展示最近一次 LLM 调用失败的真实原因。

---

## 1. 功能简介

1. **群权限检测**：定时调用 `bot_state`，缓存「接收所有消息」「主动消息」「群管理员」以及撤回他人消息 / 移除成员 / @全体成员三个管理员子权限；面板「群权限」页告诉你缺什么、该怎么开。
2. **全量消息缓存**：监听群消息事件，实时写入每群环形缓冲区并持久化（JSONL），支持去重、重启恢复；同时支持可选快审通道。
3. **定时 LLM 审核（整窗整体审核，文本+媒体）**：每 `review_interval_seconds`（默认 30 秒）把这一分钟内的全部待审消息按时间顺序整合成一段完整对话，一次性交给 LLM 整体阅读判断（含图片/文件/语音/视频/卡片等非文本消息，图片会传给多模态模型）；默认一审 + 二审 + 证据校验。审核通过后若在 2 分钟窗口内，会先撤回违规消息再执行阶梯处罚。
4. **全自动阶梯处罚**：同群同用户同日累计违规次数：第 1 次 @警告，第 2 次禁言 10 分钟 + @警告，第 3 次禁言 60 分钟 + @警告，第 4 次及以上踢出。踢出失败/无权限自动降级为禁言 1440 分钟 + @警告。
5. **防误判**：两级审核、自洽投票、原文证据校验、置信度动作上限、豁免、合并、幂等、冷却、熔断、演练模式等。
6. **WebUI 面板**：AstrBot 插件详情页内的独立中文面板，包含总览、群权限、待审队列、规则、记录、设置、测试判定、日志 8 个标签页。
7. **可配置、可观测**：完整 `_conf_schema.json`、按天统计、最近 300 条日志、审计 JSONL、可撤销禁言。

> 本插件不会、也不能替机器人“开启权限”：所有群权限都需要群主/管理员在 QQ 客户端或 QQ 开放平台手动设置，插件只做检测、展示和提示。

---

## 2. 安装与前置条件

### 2.1 安装

1. 确认 AstrBot 版本 `>=4.16,<5`，并已安装/启用 QQ 官方机器人适配器（`qq_official` 或 `qq_official_webhook`）。
2. 将整个插件目录放入 AstrBot 的插件目录：

   `<AstrBot 数据目录>/plugins/astrbot_plugin_qq_group_guard/`

   （通常为 `AstrBot/data/plugins/astrbot_plugin_qq_group_guard/`。）
3. 重启 AstrBot，在 WebUI 插件管理里启用「超绝群管理」。
4. 在 AstrBot 中配置一个可用的对话 LLM 提供商；如需指定审核模型，在插件配置里填写 `judge_provider_id` / `second_review_provider_id`。
5. 打开插件详情页 →「超绝群管理」即可进入面板。让机器人在群里收到至少一条消息（或在面板「群权限」页点「立即检测」）后，群会出现在群列表中。

依赖说明见 `requirements.txt`：正常情况下复用 AstrBot 自带的 `botpy` / `aiohttp`；仅当无法复用适配器 HTTP 层时会用插件自己的 `aiohttp` 直连。若运行环境没有安装，可在 AstrBot 的 Python 环境中执行 `pip install aiohttp>=3.9`。

### 2.2 前置条件（必须由群主/管理员手动完成）

- 机器人已加入目标 QQ 群；
- 将机器人设为群管理员；
- 在机器人资料页/QQ 开放平台开启**接收所有消息**（`recv_msg_setting=all`）。否则只能收到 @机器人 的消息，审核范围会退化；
- 如需主动消息（审计通知、被动回复失效时的兜底），开启**主动消息**；
- 在开放平台授权机器人需要的管理员子权限：**撤回他人消息**、**移除成员**、**@全体成员**；
- 授予机器人访问 `bot_state` 接口的白名单权限（否则接口可能返回 `11253`，只能退避重试）；
- 监视的群必须使用较新的 AstrBot QQ 官方适配器（支持 `on_group_message_create` 全量消息转发）。旧适配器只转发 `GROUP_AT_MESSAGE_CREATE` 时，插件只能审到 @ 消息。

---

## 3. 快速开始（建议灰度顺序）

1. 首次启用时保持默认：`dry_run=true`、`enable_kick=true`、`enable_recall=true`、`review_interval_seconds=30`、`ladder_mode="ladder_only"`。
2. 在 AstrBot 配置页或面板中启用/改写至少一条审核规则，并先填写群主的豁免与必要时设置 `whitelist_patterns`。
3. 观察面板「记录」「统计」「日志」中的演练结果，确认规则和提示词不会误伤。
4. 确认无误后关闭演练（面板「设置」→`dry_run`，或在 AstrBot 插件配置页修改），先只保留警告/撤回/禁言，确认稳定后再放开踢人。
5. 如需在 2 分钟撤回窗口内抢时间，再开启 `fast_scan_enabled`（默认关闭，会增加 LLM 调用）。

---

## 4. 配置项说明

```_conf_schema.json` 共包含提示词要求的全部配置键，另有两个可选的直连回退凭据 `appid` / `secret`。完整表格如下；配置在 AstrBot WebUI 插件配置页或「超绝群管理」面板中修改。

### 基础
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | true | 插件总开关 |
| `dry_run` | bool | true | 演练模式 |
| `debug_log` | bool | false | 调试日志 |
| `timezone` | string | "Asia/Shanghai" | 时区 |
| `data_retention_days` | int | 30 | 数据保留天数 |

### 审核调度
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `review_interval_seconds` | int | 30 | 定时审核周期（秒，默认 30 秒，最小 15） |
| `max_batch_size` | int | 200 | 整窗送审最大消息数（超过才按时间切片，每片仍整窗整体审核） |
| `max_batches_per_round` | int | 10 | 每轮最多送审切片数 |
| `context_size` | int | 5 | 窗口外附带参考上下文条数 |
| `min_text_length` | int | 2 | 最小送审文本长度 |
| `max_text_length` | int | 2000 | 最大送审文本长度 |
| `buffer_size_per_group` | int | 1000 | 每群缓冲上限 |
| `buffer_flush_seconds` | int | 10 | 缓冲区落盘间隔（秒） |
| `pending_max_rounds` | int | 3 | 失败消息保留轮数 |
| `judge_timeout_seconds` | int | 60 | LLM 调用超时（秒） |
| `max_llm_retries` | int | 1 | LLM 失败重试次数 |
| `self_consistency_votes` | int | 1 | 一审自洽投票次数 |
| `fast_scan_enabled` | bool | false | 快审通道 |
| `fast_scan_interval_seconds` | int | 20 | 快审周期（秒） |
| `fast_scan_keywords` | list | [] | 快审触发正则 |

### 权限检测
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `permission_poll_minutes` | int | 1 | 权限轮询周期（分钟，默认每分钟检查一次） |
| `permission_cache_ttl_minutes` | int | 25 | 权限缓存有效期（分钟） |
| `recheck_before_punish` | bool | true | 处罚前强制刷新权限 |
| `permission_11253_backoff_hours` | int | 6 | 11253 退避时长（小时） |

### LLM
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `judge_provider_id` | string | "" | 一审模型提供商 ID |
| `second_review` | bool | true | 开启二审复核 |
| `second_review_provider_id` | string | "" | 二审模型提供商 ID |
| `review_threshold` | int | 60 | 一审置信度阈值 |
| `second_review_threshold` | int | 60 | 二审置信度阈值 |
| `judge_temperature` | float | 0 | 审核调用温度 |

### 规则与豁免
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `rules` | template_list | 11 条内置模板（`relay_ad` 默认启用，其余 disabled） | 自定义违规审核规则 |
| `whitelist_patterns` | list | [] | 文本白名单正则 |
| `exempt_roles` | list | ["owner","admin"] | 豁免角色 |
| `exempt_member_openids` | list | [] | 豁免成员 openid |
| `judge_non_text` | bool | true | 审核非文本消息（图片/文件/语音/视频/卡片） |
| `review_images` | bool | true | 把图片附件 URL 通过 `image_urls` 交给多模态模型一起看 |
| `max_images_per_window` | int | 8 | 每轮整窗审核最多附带图片数 |
| `link_check_enabled` | bool | true | 抓取消息里的网址（标题/描述/正文摘要）交 LLM 判断是否有害 |
| `link_fetch_timeout_seconds` | int | 8 | 单个链接抓取超时（秒） |
| `link_max_urls_per_message` | int | 2 | 每条消息最多抓取链接数（每轮最多 10 个不同网址） |
| `link_preview_chars` | int | 600 | 网页正文摘要最大字数 |
| `llm_tool_enabled` | bool | true | 把禁言/撤回注册为 LLM 函数工具，由聊天模型自行调用 |
| `llm_tool_admin_only` | bool | true | 仅群主/管理员可禁言他人、解禁、撤回；普通成员只能申请禁言自己（member 填「我」） |

### 误判防护与熔断
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `tier_warn_max_confidence` | int | 75 | 置信度≤该值仅警告（不追加禁言/踢出；撤回不受此限） |
| `tier_mute_max_confidence` | int | 90 | 置信度≤该值可警告/撤回/禁言 |
| `kick_min_confidence` | int | 95 | 踢人最低置信度 |
| `user_cooldown_seconds` | int | 0 | 同用户处罚冷却（秒，0=不冷却） |
| `merge_window_seconds` | int | 60 | 多条违规合并窗口（秒） |
| `max_punishments_per_10min` | int | 5 | 每群 10 分钟处罚上限 |
| `circuit_break_minutes` | int | 30 | 熔断暂停处罚时长（分钟） |
| `llm_fail_circuit_threshold` | int | 3 | 连续 LLM 失败熔断阈值 |

### 处罚动作
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enable_warn` | bool | true | 允许 @警告 |
| `warn_mention_user` | bool | true | 警告必须 @ 违规者 |
| `warn_template` | text | 默认 @警告模板 | 警告文案模板 |
| `allow_warn_passive` | bool | true | 警告优先被动回复 |
| `allow_warn_proactive` | bool | false | 被动失败时允许主动消息 |
| `enable_recall` | bool | true | 允许撤回 |
| `recall_max_age_seconds` | int | 110 | 撤回最大消息年龄（秒） |
| `enable_mute` | bool | true | 允许禁言 |
| `default_mute_minutes` | int | 10 | 默认禁言分钟数 |
| `max_mute_minutes` | int | 10080 | 单次禁言上限（分钟；QQ 官方接口最多 7 天 = 10080） |
| `enable_kick` | bool | true | 允许移出群 |
| `kick_requires_authorization` | bool | true | 踢人前必须确认 remove_member 授权 |
| `ladder` | template_list | 4 条默认阶梯 | 同日违规次数处罚阶梯 |
| `ladder_mode` | string | "ladder_only" | 规则与阶梯关系 |
| `daily_reset_hour` | int | 0 | 每日违规计数重置小时 |

### 群级覆盖与通知
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `groups_enabled` | list | [] | 仅启用这些群 |
| `groups_disabled` | list | [] | 禁用这些群 |
| `group_overrides` | template_list | [] | 单群覆盖配置（可选） |
| `audit_group_openid` | string | "" | 审计通知群 openid |
| `notify_on_permission_change` | bool | true | 权限变化时通知审计群 |
| `notify_on_circuit_break` | bool | true | 熔断时通知审计群 |

### WebUI 面板
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `panel_auto_refresh_seconds` | int | 10 | 面板自动刷新间隔（秒） |
| `panel_records_page_size` | int | 50 | 面板记录每页条数 |
| `panel_write_admin_users` | list | [] | 面板写操作管理员用户名白名单 |

### 可选：直连回退凭据
| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `appid` | string | "" | QQ 机器人 AppID（可选） |
| `secret` | string | "" | QQ 机器人 AppSecret（可选） |


### 4.1 规则（`rules`）

每条规则字段：

- `id`：英文短标识，仅字母、数字、下划线、短横线（1–64 位）
- `name`：中文名称
- `category`：可选分类标签（仅展示/归类）
- `description`：自然语言规则定义，应清晰、可直接判定
- `include_examples`：必须判违规的正例数组
- `exclude_examples`：绝不能判违规的反例数组
- `keywords`：可选粗筛关键词（会以 `hint_rules` 形式提示给模型，仅参考不直接定罪）
- `regex_patterns`：可选正则数组（同上，作为粗筛提示；严格模式下会校验正则语法）
- `extra_instruction`：该规则的补充判定说明（会拼进审核提示词，如“哪些说法算、哪些不算”）
- `min_confidence`：该规则的最低置信度（0=沿用全局 `review_threshold`；0–100）
- `match_types`：适用消息类型（留空=全部；可选 `text` / `image` / `file` / `voice` / `video` / `card` / `other`）
- `severity`：`low` / `medium` / `high`
- `actions`：`{warn, recall, mute_minutes, kick}`；仅在 `ladder_mode` 为 `max` 或 `rule_first` 时参与动作决策
- `enabled`：是否启用

内置 11 条模板（人身攻击/辱骂、色情低俗、广告引流、刷屏灌水、隐私泄露、政治敏感、**中转站/同行引流广告（`relay_ad`，默认启用）**、诈骗/虚假承诺、赌博/博彩、引战/煽动对立、骚扰/恶意刷屏他人）——除 `relay_ad` 外默认关闭；请按群定位启用或改写。默认 `ladder_mode="ladder_only"` 时，规则只负责“是否违规”，**动作完全由同日阶梯决定**。

### 4.2 阶梯（`ladder`）

每项字段：`violation_index`（第 N 次，>=1）、`action`（`warn` / `recall` / `mute` / `kick`）、`mute_minutes`、`also_warn`。默认 4 档：

```json
[
  {"violation_index": 1, "action": "warn", "mute_minutes": 0, "also_warn": false},
  {"violation_index": 2, "action": "mute", "mute_minutes": 10, "also_warn": true},
  {"violation_index": 3, "action": "mute", "mute_minutes": 60, "also_warn": true},
  {"violation_index": 4, "action": "kick", "mute_minutes": 0, "also_warn": false}
]
```

规则与阶梯的三种关系：

- `ladder_only`（默认）：动作只取阶梯；
- `max`：阶梯与规则动作取并集，禁言时长取较大值；
- `rule_first`：规则有动作时用规则，否则回退阶梯。

### 4.3 单群覆盖（`group_overrides`）

可覆盖：`group_openid`、`enabled`、`dry_run`、`review_interval_seconds`、`review_threshold`、`enable_recall`、`enable_mute`、`enable_kick`。执行动作前仍受置信度上限、权限和全局熔断约束。`groups_enabled`（空=全部）和 `groups_disabled` 也可用于群级开关；`groups_disabled` 优先。

### 4.4 警告模板（`warn_template`）

默认模板（Markdown）：

```text
<qqbot-at-user id="{member_openid}" />

# ⚠️ 发言提醒

**你的消息违规，请文明发言。**

> 原因：{reason}

***
有异议请联系群主或管理员。
```

可用占位符：`{nickname}`、`{member_openid}`、`{rule_name}`、`{reason}`、`{text}`、`{evidence}`、`{action_desc}`、`{n}`、`{mute_minutes}`。`{reason}` 为空时回退成「消息内容涉及「规则名」」；原因与原文会去换行、转义 Markdown 符号并截断。markdown 消息使用新版 `<qqbot-at-user id="openid" />` 语法，`msg_type=2`；如果 markdown 被拒，会自动回退为不含标签的纯文本（`msg_type=0`，文本 @ 不算真实 @），回退时会去掉 Markdown 符号。`allow_warn_proactive=true` 且群有主动消息权限时，才会在被动回复不可用时尝试主动消息。

### 4.5 可选直连回退凭据

`appid` / `secret` 只在无法从 QQ 官方适配器实例读取 `adapter.appid` / `adapter.secret` 时使用；正常情况下应留空并复用适配器。面板导出时会递归移除所有含 `secret/token/password/appid/api_key/access_key` 的键，**不会**返回给前端。

### 4.6 面板写权限

面板所有接口（含读取）都要求已登录 AstrBot Dashboard（`request.username`），未登录返回 401。`panel_write_admin_users` 为空时：所有已登录用户都可以执行写操作；非空时：只有用户名在列表中的用户才能写（否则 403）。

### 4.7 全消息类型审核与规则自定义

- **所有消息类型都送审**：`judge_non_text=true`（默认）时，纯图片/文件/语音/视频/卡片等消息也会入库并进入 LLM 审核；文本为空时用占位描述（如 `[非文本消息：图片]`），并在候选消息的 `attachments` 字段带上类型/文件名/content_type/size 等元数据（语音有转写时带 `transcript`）。
- **图片看图**：`review_images=true`（默认）时，窗口内图片附件的 URL 会通过 AstrBot 的 `image_urls` 传给多模态模型（每轮最多 `max_images_per_window` 张）；模型不支持看图时可关闭该开关，仍用占位文本与元数据审核。
- **规则自定义扩展**：规则新增 `category`、`extra_instruction`（规则专属补充判定说明）、`min_confidence`（该规则最低置信度）、`regex_patterns`（正则粗筛提示）、`match_types`（适用消息类型限制）。`keywords` / `regex_patterns` 命中会以 `hint_rules` 提示给模型（仅供参考，不直接定罪）。
- **内置「中转站/同行引流广告」规则**（`relay_ad`，默认启用）：识别在群里宣传其他 API 中转站/渠道、发注册链接/邀请码、声称更便宜、拉人进群、拼车/代充等；正常咨询/比较价格不判违规。配合 60 秒审核 + 默认阶梯，第 1 次违规 = 撤回 + @警告。

### 4.8 LLM 函数工具（禁言 / 撤回）

`llm_tool_enabled=true`（默认）时，插件向 AstrBot 的 LLM 注册三个函数工具（function calling），聊天模型在被要求时直接调用：

| 工具名 | 作用 | 参数 |
|---|---|---|
| `qq_group_mute_member` | 禁言群成员（管理员可禁他人；普通成员仅可禁自己，member 填「我」） | `member`（@昵称 / 群昵称 / member_openid / 「我」）、`minutes`（默认 10，受 `max_mute_minutes` 限制）、`reason` |
| `qq_group_unmute_member` | 解除禁言（仅群主/管理员） | `member`、`reason` |
| `qq_group_recall_message` | 撤回群消息（仅群主/管理员） | `message_id`（可留空 → 自动用当前回复/引用那条）、`keyword`（按最近聊天文本找最近一条匹配）、`reason` |

约束与说明：
- 仅 QQ 群聊有效；`llm_tool_admin_only=true`（默认）时只有群主/管理员能禁言他人、解禁、撤回；普通成员只能申请禁言自己（`member` 填「我」），不能禁言别人；设为 `false` 则任何群成员都能让模型禁言/解禁/撤回任何人；
- 工具描述明确「只有被明确要求时才调用，普通聊天不要调用」；被拒绝时工具会返回中文原因；
- `dry_run=true` 时工具只返回演练结果，不调用 QQ 接口；
- `member` 解析顺序：「我/自己/本人」→ 说话者本人；消息/@ 提及 → 最近群聊记录里的群昵称（精确 → 唯一包含匹配）→ 直接当作 openid；
- 与定时审核的自动处罚互不影响；工具撤回成功后会把该消息标记已审（`verdict=recalled`），避免再次被审核处罚。

---

## 5. 操作入口（仅 WebUI 面板 / 配置，无群内指令）

本插件 **不注册任何群内指令**，也不会在群里回复命令文本。所有查看与操作统一走两个入口：

1. **AstrBot 插件配置页**（`_conf_schema.json`）：所有全局配置项（规则、阶梯、阈值、开关、豁免、群覆盖等）都在这里维护。
2. **「超绝群管理」WebUI 面板**（AstrBot Dashboard → 插件详情页）：

| 原指令操作 | 现在的面板入口 |
|---|---|
| 查看/检测群权限 | 「群权限」标签页 → 每群的权限徽章、修复提示与「立即检测」按钮 |
| 启用/关闭某群审核 | 「群权限」标签页 → 本群审核开关 |
| 查看/编辑启用规则 | 「规则」标签页 → 规则卡片、启用开关、JSON 编辑、恢复内置模板 |
| 测试判定一条文本 | 「测试判定」标签页 → 输入文本，查看一审/二审过程与结果（不执行处罚） |
| 查看处罚/审核记录 | 「记录」标签页 → 筛选、分页、演练标记 |
| 撤销可撤销的禁言 | 「记录」标签页 → 撤销按钮 |
| 切换 dry-run / 快审通道 | 「设置」标签页（或在 AstrBot 插件配置页改 `dry_run` / `fast_scan_enabled`） |
| 立即审核一轮 | 「总览」标签页 → 「立即审核一轮」 |
| 查看运行状态/日志/统计 | 「总览」「日志」标签页；导出在顶部「导出」 |

**没有任何“待审批/人工审核”指令或队列。**

---

## 6. WebUI 管理面板

### 6.1 入口与结构

AstrBot Dashboard → 插件列表 →「超绝群管理」详情页（metadata 中 `views`：`name: panel`、`target: plugin_page`）。页面由 `views/panel/index.html`、`app.js`、`style.css`、`icon.svg` 组成，纯原生 HTML/CSS/ES Module，**不引用任何外部 CDN/字体/图片**。

顶部：运行状态徽章、自动刷新开关、手动刷新、导出。下方是 6 个统计卡片与 8 个标签页：

1. **总览**：待审数、今日审核/违规/处罚、LLM 成功率、审核周期、下次审核倒计时、立即审核一轮、熔断状态、今日明细与近 7 天统计。
2. **群权限**：群名（未知显示 openid 前 8 位）、6 项权限徽章、成员角色、检测状态与时间、修复提示、本群审核开关、立即检测（同群 2 秒限流）。
3. **待审队列**：按群筛选待审消息（时间、昵称、角色、文本截断），标注是否命中快审。
4. **规则**：规则卡片/表格（名称、启用开关、严重级别、动作摘要、正反例数量）；JSON 表单校验后保存；支持新增规则、恢复内置模板，保存时保留 `__template_key`。
5. **记录**：处罚与审核记录表格，显示被审核消息原文、是否演练、动作结果、撤销按钮、分页/加载更多。
6. **设置**：按类别渲染白名单配置（bool 开关、int/float 数字输入与范围、string 输入）；保存成功/失败有 toast。
7. **测试判定**：输入文本后调用二审/一审展示，高亮最终结论、置信度与证据；不执行任何处罚。
8. **日志**：最近 300 条 `[QQGroupGuard]` 日志，等宽字体、自动滚动、手动刷新。

所有用户/模型文本均通过 `textContent` 渲染，不使用 `innerHTML` 拼装内容；自动刷新依据 `panel_auto_refresh_seconds`（0 关闭），页面隐藏时暂停，页面卸载时清理定时器。

### 6.2 面板接口

以下路由均以 `/<PLUGIN_NAME>/panel` 为前缀（bridge 中 endpoint 不带插件名前缀，直接写 `panel/xxx`）。AstrBot 4.29 的 bridge SDK 只提供 `apiGet` / `apiPost`，因此规则保存使用 POST（不伪造 `apiPut`）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `panel/overview` | 插件状态、dry-run、周期、待审、规则数、今日统计、LLM、任务存活、最近审核、熔断 |
| GET | `panel/groups` | 已登记群及 6 项权限、状态、检测时间、开关、提示 |
| POST | `panel/groups/<group_openid>/toggle` | 写入 `groups_enabled` / `groups_disabled` 并保存 |
| POST | `panel/groups/<group_openid>/recheck` | 立即刷新该群权限（2 秒限流） |
| GET | `panel/queue?group_openid=&limit=` | 待审/处理中消息队列 |
| POST | `panel/run-now` | 后台触发一轮审核（可指定 `group_openid`），不阻塞请求 |
| GET | `panel/records?group_openid=&limit=&offset=` | 审核/处罚/跳过记录 |
| POST | `panel/records/<record_id>/revoke` | 撤销可撤销的禁言；不存在返回 404 |
| GET | `panel/rules` | 当前规则 + 内置规则模板 |
| POST | `panel/rules` | 校验后写回规则并 `save_config_async`，保留 `__template_key` |
| GET | `panel/settings` | 配置白名单键当前值、类型、范围、类别 |
| POST | `panel/settings` | 仅接受白名单键，类型/范围校验后写回并保存 |
| POST | `panel/test-judge` | 走一审 + 二审，返回完整过程，不执行处罚 |
| GET | `panel/stats?days=` | 按天统计（1–366 天） |
| GET | `panel/logs?limit=` | 内存日志（1–500 条） |
| GET | `panel/export` | 导出脱敏配置、规则、群、最近记录、统计 |

统一成功响应：`{"ok": true, "data": ...}`；失败响应：`{"status": "error", "message": "中文错误", "data": ...}`。所有写操作检查 `request.username`；`limit` 限制在 1–500；`group_openid` 必须匹配 `^[A-Za-z0-9_-]{8,64}$`；`record_id` 必须匹配 `^[A-Za-z0-9_-]{4,80}$`。导出配置会移除所有敏感键。

> 说明：AstrBot 面板插件页的 `apiGet` / `apiPost` 返回宿主解包后的 `data`；如果宿主未注入 bridge，页面会显示明确的致命错误提示，请确认 AstrBot 版本 ≥ 4.16。

---

## 7. 平台限制说明（重要）

1. **没有“获取机器人所在群列表”的 API。** 群清单只能从收到的消息事件（以及适配器转发的事件）中积累；新加入但从未发言的群不会出现在面板里。即使有 `GROUP_ADD_ROBOT` 平台事件，AstrBot 当前也可能不把非消息事件转发给插件；本插件以定时轮询 `bot_state` 为主，群发现以消息事件为准。
2. **没有“拉取群历史消息/搜索群消息”的 API。** 插件只能审“从插件启动并收到消息之后”的消息；缓冲区是本地内存 + JSONL，不是 QQ 服务器历史消息。
3. **没有“帮机器人开权限”的 API。** 只能检测 + 提示群主/管理员手动开启。
4. **撤回只有 2 分钟窗口。** 默认 `review_interval_seconds=30`（1 分钟）已按撤回窗口调优：多数消息在审核时仍小于 `recall_max_age_seconds`（默认 110 秒），满足条件（`enable_recall=true`、最终判定违规、机器人有撤回权限）会先撤回违规消息再执行阶梯动作（不再受置信度上限限制）。若消息超龄（例如 LLM 响应慢或队列积压）会记 `skipped_too_old` 并跳过 `DELETE` 请求，只做警告/禁言；想更保险可开启 `fast_scan_enabled`（默认关闭）缩短命中消息的送审延迟。
5. **被动回复限制**：同一 `msg_id` 被动回复最多 5 次（管理员场景可能更高），有效期 60 分钟；Markdown 被拒时回退纯文本，纯文本 @ 不是真实 @。`msg_seq` 对每个 `msg_id` 递增。
6. **权限接口限制**：`bot_state` 的 `11253` 表示应用没有该接口访问权限（仅白名单机器人可用），只能按 `permission_11253_backoff_hours` 退避；在退避期间，插件不会把它当成有权限，也不会执行需要管理员权限的动作。
7. **群内角色**：`owner` / `admin` 默认豁免，机器人无法禁言/踢出管理员或群主。只有普通成员会被处罚。
8. **适配器版本**：若 AstrBot 的 QQ 适配器只转发 `GROUP_AT_MESSAGE_CREATE`，打开“接收所有消息”也无法采集全部群消息；请升级 AstrBot/适配器。旧版本可能只能审到 @ 消息。

---

## 8. 防误判与安全设计

- **一审 + 二审**：只有一审 `verdict=violation` 且置信度达到 `review_threshold`（默认 60）才进入二审；二审必须 `uphold=true`、置信度达到 `second_review_threshold` 且证据合法；任一步不通过 → 放行（fail-open）。
- **证据强制校验**：两审都必须给出原文连续片段（≤30 字）且 `evidence in text`，否则放行。
- **自洽投票**：`self_consistency_votes` 设为 2/3 时，一审多次独立调用，只有全部判违规且规则 id 一致才进入二审。
- **上下文**：审核输入带前后各 `context_size` 条消息与引用消息，system prompt 明确要求不扩大解释、不判引用/反讽/方言/求助。
- **规则可自定义**：正例、反例、关键词、严重级别、动作、启用开关；每轮审核都从当前配置读取规则。
- **豁免**：`exempt_roles`（默认 owner/admin）、`exempt_member_openids`、`whitelist_patterns`（正则）；机器人自身消息在提取阶段过滤。
- **置信度上限**：≤`tier_warn_max_confidence`（默认 75）只警告（不追加禁言/踢出，但**撤回照常执行**）；≤`tier_mute_max_confidence`（默认 90）不能踢；踢出还需 `enable_kick` 与 `kick_min_confidence`（默认 95）。
- **审核权限门槛**：只有通过权限检测（`status=ok` +「接收所有消息」开启 + 机器人是群管理员）的群才会采集、送审；无权限的群不采集、不进入待审队列、不调用 LLM，其既有待审消息会被标记为 `dropped/no_permission` 丢弃。权限每 `permission_poll_minutes`（默认 1 分钟）轮询一次，新群登记时立即检测一次。
- **动作不信任 LLM**：LLM 返回的 `suggested_action` / `mute_minutes` 只做展示，不直接执行；最终动作来自配置阶梯/规则，且禁言时长被限制在 `[1, max_mute_minutes]`（QQ 官方接口单次禁言上限 7 天 = 10080 分钟）。
- **合并 / 幂等 / 冷却**：同用户 `merge_window_seconds` 内多条合并（取最严重）；每个 `message_id` 只处理一次（内存 + 磁盘）；同用户同群 `user_cooldown_seconds` 内不重复处罚（默认 0，即不启用冷却）。
- **熔断**：每群每 10 分钟最多处罚 `max_punishments_per_10min`（默认 5）次；超过后暂停 `circuit_break_minutes` 分钟；连续 LLM 失败达到 `llm_fail_circuit_threshold`（默认 3）也触发熔断；有审计群时发送熔断通知。
- **dry-run**：完整流程、完整统计与演练计数，但不调用任何处罚写接口；演练计数与真实计数分开存储，不污染真实阶梯。
- **失败降级**：LLM 失败消息保留 pending，最多 `pending_max_rounds` 轮后丢弃且不处罚；踢出失败/无权限 → 1440 分钟禁言 + @警告；禁言无管理员权限 → 降级为 @警告（F6 规则）；撤回超时/无权限仅记日志，不重试。
- **权限预检**：禁言/踢出前按 `recheck_before_punish` 实时刷新权限；`11253` 或错误状态下不会假定有权限。
- **审计**：审核/处罚记录包含被审消息原文 `text`（处罚记录另有 `merged_texts`）、`stage1/stage2`、证据、违规序号、动作结果、dry-run 标记、可撤销标记；最近 200 条/群保存在内存中，并追加到 `audit_<日期>.jsonl`。
- **异常处理**：后台循环每轮 catch 异常并写日志，不会因单次异常退出；所有外部调用都有超时/重试策略；不会静默吞异常。

---

## 9. 数据文件、隐私与运维

插件数据位于 AstrBot 的插件数据目录（例如 `<data>/plugin_data/astrbot_plugin_qq_group_guard/`）：

| 文件 | 内容 |
|---|---|
| `groups.json` | 已发现群、权限缓存、检测状态、`kick_disabled` 等 |
| `counts.json` | 按 `群 + 用户 + 日期` 的违规计数（真实/演练分开） |
| `processed.json` | 已处理 `message_id` 幂等记录 |
| `audit_<YYYY-MM-DD>.jsonl` | 审核/处罚/跳过审计记录 |
| `stats.json` | 按天统计计数 |
| `buffer_<group>.jsonl` | 每群消息快照（环形缓冲持久化） |

- `data_retention_days` 控制审计记录、统计、幂等记录与违规计数的保留（默认 30 天）。缓冲区存档按设计用于重启恢复，消息文本也会落盘；如群内消息敏感，请自行控制目录权限并定期清理旧文件。
- `groups.json` 中的 `kick_disabled` 在遇到 `40103011/40103012` 后会被置为 `true`，防止反复失败；恢复移除权限后，需要停插件、手动把对应群的 `kick_disabled` 改回 `false`（或删除该群记录）再重启。也可通过清空该字段后让插件重新登记。
- 消息内容会发送给配置的 LLM 提供商进行审核；请确认符合你所在组织/地区的数据处理要求。
- 面板导出不包含 `appid/secret/token`；但审计记录、缓冲区、配置页本身仍需限制访问权限。
- 审计群（`audit_group_openid`）通知发送失败只记录 warning，不影响主流程。

---

## 10. 开发与测试

### 10.1 模块职责

| 文件 | 职责 |
|---|---|
| `main.py` | 插件入口、事件采集、后台循环、Web API 面板接口、调度与聚合 |
| `qq_api.py` | QQ OpenAPI v2 封装：token 缓存/提前刷新、限流、重试、bot_state/info/members、禁言/撤回/移除/发消息；优先复用 botpy HTTP |
| `permission.py` | `bot_state` 映射、权限判断、缓存、轮询、11253 退避与权限提示 |
| `buffer.py` | 消息提取与清洗、环形缓冲、去重、快审标记、JSONL 持久化与恢复 |
| `judge.py` | 一审/二审、自洽投票、JSON/证据校验、fail-open、测试判定 |
| `punish.py` | 置信度上限、阶梯/规则动作、合并、幂等、冷却、熔断、执行与降级、审计、撤销 |
| `rules.py` | 规则/阶梯归一化与校验、动作组合、单群覆盖 |
| `store.py` | 群注册表、违规计数、幂等记录、审计记录、时区/日期工具 |
| `stats.py` | 按天统计与保留策略 |
| `logs.py` | 内存环形日志 Handler |
| `defaults.py` | schema 默认值加载、面板可写设置白名单与校验 |
| `views/panel` | 原生 HTML/CSS/JS 管理面板 |
| `tests` | pytest 单测（全部使用 mock/stub，不发真实网络请求） |

### 10.2 运行测试与编译检查

在插件目录执行（测试环境需要 pytest、pytest-asyncio 和 PyYAML；AstrBot 本身不是测试强依赖，测试会注入轻量 stub）：

```bash
python -m compileall .
python -m pytest -q
node --check views/panel/app.js
```

测试覆盖验收点：权限映射与 11253 退避、LLM 阈值/二审/证据/脏 JSON/自洽投票、阶梯与跨天重置、计数重启恢复、dry-run 零写接口、撤回超龄、无管理员降级、踢出失败/无权限降级、幂等、10 分钟第 6 次熔断、三种 `ladder_mode`、token 缓存与提前刷新、HTTP 200 错误码、429/5xx 重试、401 token 刷新、缓冲区去重/环形/重启恢复/JSONL/快审隔离、面板 401/403/白名单/越界校验/配置写回/撤销 404/测试判定不处罚/导出脱敏。

### 10.3 开发约定

- 代码全异步；事件监听只入缓冲，不回复、不阻塞；
- 所有 QQ API 调用统一封装在 `qq_api.py`；
- 使用 `dataclass`、类型注解；
- 重要事件写 `INFO`，异常写 `WARNING`，LLM 原始返回写 `DEBUG`，日志统一带 `[QQGroupGuard]` 前缀；
- 禁止引入“人工审核/审批队列”；所有处罚自动决策；
- 面板禁止外部 CDN、禁止 `innerHTML` 注入用户数据、禁止返回密钥。

---

## 11. 常见问题（FAQ）

**Q1：面板显示 `no_permission_11253` 是什么？**
`bot_state`（以及 `info`）接口可能只对白名单机器人开放；拿到 `11253` 时插件会把该群标为 `no_permission_11253` 并按 `permission_11253_backoff_hours`（默认 6 小时）退避，期间不会把旧缓存当作有权限。可以申请白名单，或在面板「群权限」页点「立即检测」强制重试；退避逻辑仍会遵守配置时长。 

**Q2：撤回报 `40064004`（已超时）怎么办？**
QQ 只允许撤回 2 分钟内的消息。默认 1 分钟审核周期已尽量让消息在窗口内被判定，但 LLM 较慢、队列积压或 `recall_max_age_seconds`（默认 110 秒）判定超龄时仍会跳过撤回，插件会直接记 `skipped_too_old`，不调用 `DELETE`，所以通常不会真的收到 `40064004`。如果仍收到，记录会记下错误码且不重试；也可以开启快审（`fast_scan_enabled=true` + `fast_scan_keywords`）进一步抢时间。

**Q3：报 `40062003`（无操作权限）或 `40103011/`40103012` 怎么办？**
- `40062003`：机器人不是管理员或没有撤回权限；让群主把机器人设为管理员并授权。
- `40103011`：平台端“移除群成员”开关未开。
- `40103012`：群主关闭了移除成员权限。
后两者会写日志并把该群 `kick_disabled` 置为 `true`，避免重复失败；该次动作降级为禁言 1440 分钟 + @警告。修复权限后，按第 9 节说明将 `groups.json` 中该群 `kick_disabled` 改回 `false` 并重启（或删除该群记录后重新检测）。 

**Q4：没有收到警告/禁言，是插件坏了吗？**
先看「记录」里的 `dry_run` 与 `results`，再看面板「总览」「群权限」中的权限与 LLM 状态。常见原因：仍在演练模式；未启用任何规则；置信度未达阈值；角色是管理员/群主被豁免；权限不足；`bot_state` 缓存不可用；LLM 失败导致 fail-open；`circuit_break` 熔断。 

**Q5：面板里没有群？**
插件没有办法向 QQ 拉取群列表；需要机器人在群里收到至少一条消息，或在 AstrBot 适配器转发相关事件后才会登记。若刚加入、群里无人发言，可以先在群里 @ 机器人或发一条消息，再用面板「群权限」页的「立即检测」。 

**Q6：为什么警告是纯文本“@昵称”，不是真正的 @？**
QQ 官方限制：真正的 @ 必须用 markdown `msg_type=2` 且包含 `<qqbot-at-user id="openid" />`，部分机器人/场景会被拒绝；失败后插件回退纯文本 `@{nickname}`（仅文字，不是真实 @），并在日志中记录。请在开放平台确认 markdown 权限及实现条件。 

**Q7：为什么第 4 次没有踢人，而是禁言 1440 分钟？**
可能原因：`enable_kick=false`；`kick_min_confidence` 未达到（默认 95）；置信度仅 91–94（95 以下会按“踢出降级”成 1440 分钟禁言 + 警告）；机器人没有移除成员权限；`kick_disabled` 已在该群被置为 true。请查看记录/日志和权限徽章。 

**Q8：面板写操作报 401/403？**
401 表示当前 Dashboard 会话未登录或已过期；403 表示 `panel_write_admin_users` 非空且你的用户名不在白名单中。请重新登录，或调整白名单；读接口同样要求 Dashboard 登录会话（未登录返回 401）。 

**Q9：配置修改后何时生效？**
规则、阈值、开关等下一轮审核即生效（定时轮询或面板「立即审核一轮」后）；后台循环的间隔类配置（如 `permission_poll_minutes`、`buffer_flush_seconds`）在下一轮循环读取最新值；启用/禁用/调度相关配置保存后即时写入配置文件。面板「设置」或 AstrBot 插件配置页保存后直接写入配置文件。 

**Q10：机器人回复或其他机器人消息会被审吗？**
机器人自身消息通过 author 的 `bot` 字段过滤；其他机器人消息也会被过滤（当 `bot=true` 时）；`self` 消息不会被处罚。“@机器人”的正常成员消息仍会被审核（只要群开启了全量消息或适配器转发了它）。 

---

## 12. 风险与免责声明

- 本插件会依据 LLM 判断**自动执行**群禁言、撤回、移出群等操作，即使做了两级审核、证据校验、阈值上限和演练模式，仍存在误判、漏判、API 变更、模型异常导致误操作的风险。强烈建议先长期使用 `dry_run=true` 观察并逐步放开。
- QQ 官方接口、权限策略、错误码和 AstrBot 适配器行为可能随平台/版本变化；本插件按撰写时的公开文档与 AstrBot 4.29.x 源码实现，不保证在所有版本组合下完全兼容。遇到接口差异时请查看日志并升级 AstrBot/适配器。
- `bot_state` 的 `11253` 白名单限制、群权限手动配置、全量消息可用性、撤回窗口等均受平台限制；插件无法绕过平台权限，也不对因此导致的漏审、无法撤回或无法处罚负责。
- 插件会把群消息内容发送给你配置的 LLM 提供商；请自行评估数据合规、隐私与所在地区法律法规要求，并限制数据目录和 Dashboard 的访问权限。
- 本插件不是 QQ 官方或 AstrBot 官方产品；作者不对因使用本插件造成的群管理争议、数据损失、账号处罚或其他直接/间接损失承担责任。使用即表示你理解并接受这些风险。

---

## 13. 许可与发布说明

- 本插件以 MIT License 开源，详见仓库根目录 `LICENSE`。
- 仓库地址：<https://github.com/Zxin-Pro/astrbot_plugin_qq_group_guard>
- CI：push / PR 自动运行 `pytest` 与 `compileall`；推送 `v*` tag 时自动构建 `astrbot_plugin_qq_group_guard_v<版本>.zip`（含同名插件目录，可直接解压到 AstrBot 的 `data/plugins/`）并上传到 GitHub Release。
