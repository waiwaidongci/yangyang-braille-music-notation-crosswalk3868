# 盲文乐谱教学用的音段和反复记号的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`check-notation-round-trips` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-music-crosswalk` | `accepted`、`rejected` |
| 2 | `source-rejections` | `rejected` |
| 3 | `publish-music-notation` | `generation`、`applied` |
| 4 | `trace-braille-music-symbol` | `outcome`、`scope`、`generation` |
| 5 | `check-notation-round-trips` | `status`、`violations`、`generation` |
| 6 | `record-score-symbol-trace` | `outcome` |
| 7 | `open-repair-case` | `created` |
| 8 | `resolve-repair-case` | HTTP 409 |
| 9 | `stage-music-crosswalk` | `accepted`、`rejected` |
| 10 | `preview-source-correction` | `cleared_locations` |
| 11 | `publish-music-notation` | `generation`、`applied` |
| 12 | `check-notation-round-trips` | `status`、`violations`、`generation` |
| 13 | `trace-braille-music-symbol` | `outcome`、`scope`、`generation` |
| 14 | `replay-reading-trace` | `changed`、`outcome` |
| 15 | `resolve-repair-case` | `status`、`report` |
| 16 | `review-reading-trace` | `review_sequence` |

## 抽签查谱端到端演示

在工程根目录对新库运行：

```sh
python3 -m service --db state/lottery-demo.sqlite3 demo --scenario fixtures/lottery-demo.json
```

夹具用“东西两柜各两张凭条、两本旧错册分别标注同柜两张、四支签各取两张、
`miss_limit=1`、`cross_limit=2`”的题设例子，依次核对：

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `configure-lottery-cylinder` | `created`、`cross_count=2`、`worst_miss=1`、两册各漏 1 支签 |
| 2–3 | `read-lottery-cylinder` / `read-lottery-ticket` | 筒号回读每签凭条与柜子；签 1 为东柜两张且不跨柜 |
| 4 | `draw-lottery-ticket` | `probability=0.25`、`equal_chance=true` |
| 5–6 | `submit-review-return` | 签位未齐 `wrong_count=null`；齐两张后 `complete=true`、`wrong_count=1` |
| 7 | 同一回条重复提交 | `duplicated=true`，仍只认一份 |
| 8 | 同一回条改答案再交 | HTTP/CLI 409 `duplicate_return_answer` |
| 9 | `read-lottery-error-book` | 东册漏检签号 `[4]`，可凭册名复查 |
| 10–12 | `publish-lottery-score-version` | v2 读法不变、v3 改 e1 谱位、v4 换回原样 |
| 13 | `pending-review-queue` | e1 因中间换读留在待查；e2 全程同读法获抵现版复核；计数 3/1/0 |
| 14–15 | `record-manual-review` + 队列 | e1 现版人工复核有效；计数变为 2/1/1 |
| 16 | 两道限额配不出签 | 409 `lottery_allocation_infeasible` |

`tests/test_lottery.py` 另含配签穷举最优性、等概率抽签、两人各二十回并发一致性、
同回条并发去重、重启持久化、HTTP/CLI 契约，以及“40 次查签第 38 位快于 100ms”的
性能回归。
