# yangyang-braille-music-notation-crosswalk

盲文乐谱教学用的音段和反复记号进入服务后，由盲文乐谱跨制式检索流程输出标注制式转换依据的乐谱节段定位结果。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 snapshot state/demo-backup.sqlite3
python3 -m service inspect-snapshot state/demo-backup.sqlite3
python3 -m service --db state/live.sqlite3 serve
```

抽签查谱（待复核入口的配签、抽签、回条、换版抵核与队列）有独立端到端夹具：

```sh
python3 -m service --db state/lottery-demo.sqlite3 demo --scenario fixtures/lottery-demo.json
python3 -m service actions | python3 -m json.tool | grep lottery
```

使用 Python 3.11.2。已有 pytest 的环境也可以运行 `pytest -q`。`demo` 读取 `fixtures/demo.json` 并校验每一步的响应。首次演示使用新的 SQLite 路径，下一次完整演示可换一个路径。每个业务动作都是 CLI 子命令，可用 `--input` 接收 JSON 文件或标准输入。`snapshot` 如遇同名目标会返回结构化冲突，`inspect-snapshot --sha256` 可核对预期摘要。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
curl -fsS http://127.0.0.1:20002/health
docker compose down
```

Compose 默认绑定本机端口 20002，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

## 目录结构

```text
service/             业务服务包
  __main__.py       运行 python3 -m service 的入口
  cli.py            argparse 子命令及 JSON 输入
  application.py    事务分发、重试回执和审计记录
  http_api.py       ThreadingHTTPServer 接口与错误响应
  storage.py        建表、SQLite WAL 和事务管理
  maintenance.py   SQLite 快照与摘要校验命令
  snapshot.py      复制已提交状态并原子发布备份文件
  snapshot_report.py  备份完整性、摘要与表行数
  domain/           持久化业务状态、约束和计算
    intake.py          Admit changing source feeds with immutable batch contents and row quarantine.
    locator.py         Serve contextual lookups and preserve the evidence seen by reading-room operators.
    projection.py      Fold deliveries into versioned source indexes with per-entity revision fences.
    semantics.py       Resolve Braille music token crosswalks without losing notation context.
    verify.py          Compute coverage checks from the durable read model and compare successive reports.
    workflow.py        Expose publication, integrity checking, and contextual reading-room actions.
    lottery.py         抽签查谱：等占用配签优化、两道限额、抽签、回条去重、换版读法抵核与待复核队列。
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试
fixtures/            演示步骤及可复用业务示例输入
docs/                API、运维与业务操作步骤
examples/            可执行的 HTTP 请求样例
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo 和 run 快捷命令
```

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [抽签查谱 HTTP 示例](examples/lottery.http)
- [端到端演示](docs/SCENARIO.md)
- [备份与恢复](docs/OPERATIONS.md)
