# 运维说明

CLI 及 HTTP 使用同一 SQLite 文件。SEARCH_DB 可配置路径，SEARCH_HOST
和 SEARCH_PORT 可配置 HTTP 监听。默认绑定 127.0.0.1:8080。服务面向可信操作人员，
对外部署时由调用方提供认证、网络访问控制和 TLS。

连接开启外键校验，WAL 允许读取已提交快照。动作、审计及可选回执在同一写事务内
提交。业务拒绝会完整回滚当前动作。只读审计可以和业务动作并行。

维护时用 SQLite 的备份接口创建一致备份。恢复前停止进程并确认目标路径；
重启后运行 `python3 -m service.probe` 检查状态。容器重建时保留 Compose 卷。

贴条板的写动作（`confirm-paste`、`confirm-unpaste` 及其同义名）与
`publish-source`/`withdraw-source` 的失效钩子都在同一个 `BEGIN IMMEDIATE`
写事务内提交，因此重录与贴入确认并发时按拿到写锁的入账先后串行，不会出现
交叉占位或旧版本落板。两个确认族各有两条幂等防线：调用方的
Idempotency-Key 回执（这些动作已登记在 `REPLAY_ACTIONS`），以及领域层
按 `(desk, board, paste)` 自然键的回读——无键重试也不会重复占位或二次腾位。
规划与回读不使用幂等缓存，每次基于最新已确认贴段与当前来源/授权重算。

贴板演示使用独立场景文件：
`python3 -m service --db state/mix-board.sqlite3 demo --scenario fixtures/mix-board-demo.json`。
演示库与既有 `state/demo.sqlite3` 互不影响；同一 SQLite 文件仍由 WAL 与
外键约束保护。
