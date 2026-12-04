# 录音提示表片段操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `grant-desk` | desk, revision |
| 2 | `desk-access` | audiences |
| 3 | `publish-source` | version, enabled, source |
| 4 | `publish-source` | version, enabled, source |
| 5 | `publish-source` | HTTP 422 |
| 6 | `find-overlapping-cues` | policy_revision, source_generation |
| 7 | `build-mix-reference` | version, answer |
| 8 | `read-answer` | version, evidence_at |
| 9 | `queue-delivery` | state, channel |
| 10 | `preview-delivery` | status, answer_version |
| 11 | `explain-find-overlapping-cues` | decision |
| 12 | `publish-source` | version, source |
| 13 | `explain-find-overlapping-cues` | decision |
| 14 | `read-answer` | HTTP 410 |
| 15 | `reconcile-deliveries` | eligible, invalidated |
| 16 | `cancel-delivery` | state |
| 17 | `build-mix-reference` | version |
| 18 | `answer-diff` | changed |
| 19 | `block-desk` | blocked |
| 20 | `read-answer` | HTTP 403 |

## 混音席贴条板演示

在新数据库运行
`python3 -m service --db state/mix-board.sqlite3 demo --scenario fixtures/mix-board-demo.json`。
场景按业务顺序覆盖贴条板的全部不变量（共 18 步，最后一步为冻结后 403）：

| 阶段 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 授权与发布两条相邻获批录音 | `grant-desk` / `publish-source` | revision, version, enabled |
| 覆盖优先、换段最少拼法 | `plan-mix-pastes` | status=complete, segment_count=2, switches=1, covered_ticks=2400 |
| 贴入确认与无键重试 | `confirm-paste` | inserted=true 后 inserted=false |
| 重叠贴入拒绝 | `confirm-paste` | HTTP 409 |
| 回读版本与占用 | `read-mix-board` | occupied_ticks=1200, counts.confirmed=1 |
| 重录换版使已贴段失效 | `publish-source` v2 | version=2；随后 read counts.removal_pending=1 |
| 待撤区间仍占位、别处照常检索 | `reconcile-mix-board` / `plan-mix-board` | pending_count=1；新拼法 segment_count=1 |
| 撤贴确认与重试 | `confirm-unpaste` | released=true 后 released=false, state=removed |
| 回读与补拼新版录音 | `paste-board` / `plan-mix-pastes` | counts.removed=1；segment_count=2, switches=1 |
| 冻结坐席 | `block-desk` / `read-mix-board` | blocked=true；HTTP 403 |

并发与重试的更强保证由 `tests/test_mix_board.py` 与
`tests/test_mix_board_solver.py` 覆盖：600 组随机小实例与穷举 oracle 对齐，
线程并发验证相同确认只占位一次、重叠确认只有一个占有人、重录/确认竞态按入账
先后收敛到两种合法结局之一。
