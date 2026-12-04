# 二维动画素材预览列表操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-catalog` | revision, created |
| 2 | `stage-policy` | revision |
| 3 | `publish-catalog` | generation |
| 4 | `publish-policy` | generation |
| 5 | `stage-catalog` | revision, created |
| 6 | `publish-policy` | HTTP 409 |
| 7 | `interleave-previews` | candidate_count, query, deadline |
| 8 | `record-signal` | HTTP 422 |
| 9 | `record-signal` | inserted |
| 10 | `record-signal` | inserted |
| 11 | `read-preview-credit` | credited_team, selection |
| 12 | `summarize-preview-experiment` | comparable |
| 13 | `interleave-previews` | HTTP 409 |
