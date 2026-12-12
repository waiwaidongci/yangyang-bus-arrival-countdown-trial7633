# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | `/health` | 就绪状态和 WAL 模式 |
| GET | `/v1/actions` | 当前服务可用的命令 |
| POST | `/v1/actions/assign-arrival-display` | 执行业务查询，返回决定与代际 |
| POST | `/v1/actions/{action}` | 发布、实时排除、回执复核或统计 |
| GET | `/v1/audit?limit=25` | 最近已提交动作，返回摘要和序号 |

POST 使用 `application/json` 和固定 `Content-Length`，最大 256 KiB。成功响应为
`{"result":{…},"replayed":false}`。错误响应包含 `error.code` 与 `error.message`。
版本竞争返回 409，非法业务参数返回 422，数据库繁忙返回 503。应在重试 409 前读取
`status`，核对代际和排除序号。修改命令支持 `Idempotency-Key`，原请求内容和回执绑定。
同一键不同内容返回 409。业务查询总是重新读取在线状态。

业务查询体含 `query` 对象。可选 `expected_generation`、`expected_epoch` 用于拒绝过期前提，
`save_receipt` 为真时签发短格式回执标识。`review-receipt` 可带原始 `query` 重新核验结果摘要。
查询响应的 `decision.used` 是实际引用或选择的源记录，用于定位证据。业务字段见 [领域说明](../DOMAIN.md)。

| 命令 | 请求重点 |
| --- | --- |
| `stage-rows` | `draft`、`rows`、可选 `base_generation` 与 `replace`。用 `{"id":"…","op":"withdraw"}` 撤销已有记录 |
| `inspect-draft` | `draft`，返回已接纳记录和隔离摘要 |
| `trial-release` | `draft`、唯一的 `review`、`expected_generation`、`expected_epoch`、`queries` 与 `max_impacts`；`rotation` 可选，用于补全或覆盖草稿里的轮播内容 |
| `review-impact` | `review`，返回变更数、丢失数、准入结论及已提交代际 |
| `rotation-plan` | `review`，返回试发布编号对应的 `benefit`、`worst_case`、每轮站群和每种暂停组合的安排 |
| `publish` | `draft`、`expected_generation`，做过试查的草稿必须带通过的 `review` |
| `rollback` | `expected_generation`、`target_generation` |
| `exclude` / `restore` | `id`、`reason`、`expected_epoch` |
| `reconcile-exclusions` | `expected_epoch` 与不重复的 `items`，每项含 `id`、`excluded` 与 `reason` |
| `exclusion-history` | `after_epoch` 和 `limit` |
| `release-history` | `before_generation` 和 `limit` |
| `coverage` | `window`、可选 `generation`、`before_sequence` |
| `compare-coverage` | `baseline`、`candidate` 和 `window`，同查询、同排除代际配对 |
| `trace-lookups` | 原始 `query` 与可选 `limit` |

## 试查与发布

`trial-release` 用 1 至 20 个不重复查询分别访问已发布和草稿内容。两次执行共享相同的实时排除状态。
草稿使用 SQLite 保存点试发布，随即回退。试查只记录输入与结果的摘要以及变化类型，不进入线上覆盖率统计。
只要有一条查询从命中变为无结果就拒绝发布。其余变动数不得超过 `max_impacts`，缺省为零。
草稿内容、业务算法、排除序号或线上版本变化后需要重新试查。令牌绑定草稿并只能用于一次成功提交。

草稿含 `rotation` 记录时，`trial-release` 同时算定晚高峰轮播安排。可在请求里用 `rotation` 对象补全
字段（如换乘人数与可暂停站群），服务按合并后的内容选安排并把结果记在该 `review` 名下，之后用
`rotation-plan` 查询。正式发布沿用同一份安排；发布后 `assign-arrival-display` 返回的
`decision.rotation` 给出本轮 `planned` 站群、实际 `round`、`benefit`、`worst_case` 和因暂停退出的
站群。

## 覆盖率

`coverage` 的 `overall` 增加 `boards`、`countdown_boards` 和 `countdown_rate`：按实际播出的实体
站牌去重，同一代际、同一排除序号下重复查同一块牌只计一次，因此重复查牌不会抬高倒计时覆盖率。
`ready_rate` 仍按查询次数统计，包含时刻表结果；`countdown_rate` 只看倒计时牌占比，供运营单列
观察。

[HTTP 请求样例](../examples/actions.http)包含完整顺序。


## 运行与恢复

CLI 和 HTTP 使用同一个 SQLite 数据文件。通过 `SEARCH_DB` 指定本地数据库路径，通过
`SEARCH_HOST` 和 `SEARCH_PORT` 配置监听地址与端口。默认绑定 `127.0.0.1:8080`，Compose 在容器
内监听全地址并将宿主端口映射到回环地址。接口用于可信操作方，跨信任域使用时在上游网关
校验身份并填入业务权限字段。查询结果和回执受当前发布代际及排除代际约束。

更新动作和回执在同一 `BEGIN IMMEDIATE` 事务提交，失败完全回滚。WAL 允许运维读取提交前的
稳定快照。draft 接受部分有效数据，报错行存储摘要和拒绝原因。排除覆盖层可即时屏蔽指定记录，
可跨发布和回滚继续生效。所有新发布和回滚都取得新的代际，旧回执永久失效。

```sh
python3 -m service --db state/service.sqlite3 snapshot state/backup.sqlite3
python3 -m service inspect-snapshot state/backup.sqlite3
```

备份使用 SQLite 在线备份接口，输出可核对 SHA-256 的独立文件。恢复时先停止写入服务，保留
故障现场的完整数据库及 WAL，再将核对通过的备份恢复到新路径并重新配置 `SEARCH_DB`。
重启后检查 `health` 与 `status`，执行一次针对恢复代际的业务调用。Compose 命名卷在
`docker compose down` 后保留。发布历史与在线观测保留在数据库中，按存储预算归档独立备份。
