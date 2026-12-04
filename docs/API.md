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

## 混音席贴条板动作

贴板动作与既有动作共用同一 SQLite、审计与回执事务。规划/回读类动作始终按当前
已确认状态重算；两个确认族同时在领域层按自然键幂等，并登记为可重放动作。

| 动作 | 主要入参 | 说明 |
| --- | --- | --- |
| `plan-mix-pastes` | desk, at, board, query{scene,fps,in,out,track 或 tracks} | 求覆盖最大、换段最少的拼法；返回 `segments`、`segment_count`、`switches`、`covered_ticks`、`gaps`、`pending_removal` |
| `confirm-paste` | desk, at, board, paste, source, version, start_tick, end_tick（或 fps/in/out） | 确认贴入并占位；同 `paste` 重试返回既有段且 `inserted=false`；区间重叠 409 `paste_overlap`，旧版本 409 `recording_superseded` |
| `confirm-unpaste` | desk, at, board, paste | 撤贴确认并腾位；重复调用返回 `released=false`、`state=removed` |
| `read-mix-board` | desk, at, board | 回读各段 `state`/`source`/`version`/`recording_version` 与 `pending_removal` 待撤区间、计数与占用刻度 |
| `reconcile-mix-board` | desk, at, board | 重新清扫证据，返回 `invalidated`/`pending_removal` 与 `newly_invalidated` |

同一能力提供一组同义动作名（如 `plan-mix-board`、`plan-paste-board`、
`confirm-mix-paste`、`confirm-mix-unpaste`、`paste-board`、`list-mix-pastes`、
`reconcile-pastes` 等），均映射到同一组领域函数。常见错误码：404 `paste_missing`；
409 `paste_overlap`、`recording_superseded`、`recording_not_approved`；
403 `access_inactive`/`access_blocked`；422 时间码与区间参数非法。

`publish-source` 与 `withdraw-source` 在原事务内追加贴板失效：来源头换版后，
绑定旧版本的贴段进入 `removal_pending`；待撤区间仍占位，直到
`confirm-unpaste`。重录与贴入确认并发时由 `BEGIN IMMEDIATE` 的入账先后决定
结局，测试可接受「先贴后录→待撤」或「先录后贴→`recording_superseded`」。
