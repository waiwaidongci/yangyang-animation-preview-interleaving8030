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

## 预览检索续页

`interleave-previews` 的请求携带 `decision`（检索标识）、`key`、`visitor`、`query`、
`time`，可选 `locale` 与 `page_size`（1–100，默认取规则 `depth`）。首次调用建立检索并
返回第 1 页；继续时再带以下任一游标：

| 字段 | 含义 |
| --- | --- |
| `page` | 指定页码。只能取已发过的页（重试）或下一页（新发），跳页返回 409。 |
| `after` | 上一页回执，等价于该页的下一页。 |

不提供游标时重复第 1 页，因此原请求重试不会占用新的候选；继续检索须显式给出
`page` 或 `after`。响应除原有 `ranking`、`query`、`candidate_count`、
`deadline`、`visitor`、`eligibility` 外，还包含 `search`、`page`、`page_size`、
`receipt`、`has_more`、`next_page`。`receipt` 是该页回执；`read-preview-page` 以
`{"receipt": …}` 读取任一历史页的原始内容。

同一 `decision` 绑定固定的目录、访问者、查询词与语言环境，改变任一字段返回 409
`search_changed`。旧页重试在无新下架时返回上次补好的页（`inserted` 为 false），
有新下架时保留其余素材、按初始顺序补位并记为已发出（`inserted` 为 true）。
