# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 抽签查谱（待复核入口）

抽签查谱是注册在同一动作分发器上的一组动作，CLI 下同名子命令可用 `--json` 或
`--input` 调用。所有写动作与审计在同一 SQLite 写事务内提交，业务拒绝整体回滚。

配签边界：一筒最多 8 支签；圈定 2–6 张凭条；每支取 1–3 张且不超过圈定数；旧错册
1–6 本、每本至少标注一张圈内凭条。`签数 × 每签张数` 必须能被凭条数整除，保证每张
凭条在筒里占的签数相同；否则参数非法（422）。

| 动作 | 关键输入 | 关键返回 |
| --- | --- | --- |
| `configure-lottery-cylinder` | `cylinder`（可省略，按配法摘要生成）、`score_set`、`version`（出签谱版，默认 v1）、`receipts:[{id,cabinet}]`、`ticket_count`、`slots_per_ticket`、`books:[{name,receipts[]}]`、`miss_limit`（每本共同漏签上限）、`cross_limit`（跨柜签上限）、`preference`（`cross_first` 默认 / `miss_first`）、可选 `readings` | 筒号、每支签的凭条与柜子、`book_misses`（册名→漏检签号）、`book_miss_counts`、`cross_tickets`、`cross_count`、`worst_miss`、`hardest_books`、`occurrences_per_receipt`、`pareto_frontier`、`created` |
| `read-lottery-cylinder` | `cylinder` | 完整配签回读加 `progress`（抽签数、回条数、已结轮次） |
| `read-lottery-ticket` | `cylinder`、`ticket`（签号） | 该签的位置、凭条、柜子、`cross_cabinet` 与直接回条结算进度 |
| `read-lottery-error-book` | `cylinder`、`book`（册名） | 该册漏检签号及每支漏检签的凭条/柜子，供凭册名复查 |
| `draw-lottery-ticket` | `cylinder`、可选 `operator`、可选 `draw_id` | 等概率（`1/ticket_count`）抽中的 `ticket_no` 与整签内容、`draw_id` |
| `submit-review-return` | `return_id`（回条编号，业务去重键）、`cylinder`、`ticket`、`receipt`、`verdict`（`error`/`correct`，兼容 有错/无错/wrong/no_error 等）、`reading:{position,meaning,translation,braille}`、可选 `draw_id`、`checked_version`、`examiner` | `accepted`、`duplicated`、`complete`、`wrong_count`（签上位置未齐时为 null，齐了才报数）、`wrong_receipts`、`credit` 版本抵复核结论、`round` |
| `read-lottery-draw` | `draw_id` | 本轮签号、已核凭条、各回条、`complete` 与 `wrong_count` |
| `lottery-cylinder-report` | `cylinder` | 全部抽轮的签号/报数、已结轮次与错谱总数、静态漏检指标 |
| `publish-lottery-score-version` | `score_set`、`version`、`readings`（列表或 receipt→读法映射）、可选 `note` | 新版本 `generation`、`current_version`、已重算的各回条抵复核状态计数 |
| `pending-review-queue` | `score_set` | 当前版队列：每项 `status` 为 `pending`/`credited_lottery`/`reviewed_manual`，附 `reason`、`lottery_credit`、`manual_review` 与汇总 `counts` |
| `record-manual-review` | `score_set`、`receipt`、`examiner`、`version`（必须是现版）、可选 `verdict`/`reading`/`note` | `created`、`status: reviewed_manual`；对旧版提交返回 409 `manual_review_stale` |

同名处理器还注册了一批别名动作，例如 `allocate-lottery-tickets`、
`get-lottery-cylinder`、`check-lottery-ticket`、`draw-lottery`、
`submit-lottery-return`、`lottery-round-report`、`publish-score-version`、
`pending-review`、`record-manual-review` 等，`GET /v1/actions` 可查看全部名称。

### 配签择优

配签器穷举有界空间内所有满足“每凭条等出现次数”的签组多重集，过滤两道限额后，按
`(跨柜签数 X, 最难查册漏签数 M, 规范序)` 取默认较省配法（`preference=miss_first`
时按 `(M, X, 规范序)`）。响应中的 `pareto_frontier` 给出所有非支配的 `(X, M)` 代表
配法；因此“少跑跨柜签且不增加最难册漏签”或“少漏签且不增加跨柜签”的改进点都可在
前沿中复查。两道限额无可行配法时返回 409 `lottery_allocation_infeasible`，
`error.details` 回显输入限额与册名，值班员据此知道限额配不出签。

### 读法与换版

读法指纹只由结论与谱位、音义、译名、盲文写法五项组成；馆藏编号、署名不影响读法。
回条按原签（出签版与抽中凭条随签保留）结数，换版后晚到的记录仍计入原抽轮报数，
不会改写原签结果。对每条回条，系统从出签版的下一版到现版逐版比对读法：全部一致才
把该回条计作现版一次复核（队列项 `credited_lottery`）；任一中间版本读法不同（即使
后来换回原样）都判为 `diverged`，凭条留在现版待查。现版人工复核始终有效并优先于
抽签抵核状态。

### 并发与去重

同一张回条（同一 `return_id`）并发提交时，写事务串行化：答案相同的重复提交返回
`duplicated:true` 且只落一份；答案不同的第二张返回 409 `duplicate_return_answer`
并退回。同一抽轮（`draw_id`）内同一签位只接受一份回条；不带 `draw_id` 的直接核签
按 `(筒, 签号, 凭条)` 结算一次。
