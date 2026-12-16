# InfluxDB 兼容中间件（SQLiteAnything / influxdb）

> 用一条 SQLite 文件提供 **InfluxDB 1.8 HTTP API 的实用子集**：line protocol 写入、
> InfluxQL 查询（SELECT / 聚合 / SHOW / 库表管理）、`/ping` 与 `/health`。
>
> 目标与其它中间件一致：不是「函数级 mock」，而是让 **curl、1.8 风格的 Python
> `influxdb` 客户端、控制台** 直接连上来；不支持的能力（GROUP BY、连续查询、鉴权等）
> 在第 5 节明确登记并返回 400，不静默假装成功。

## 1. 概览

| 项 | 值 |
|---|---|
| 协议 | HTTP/1.1 + InfluxDB 1.8 HTTP API 子集（`/ping` `/health` `/write` `/query`） |
| 写入 | line protocol：float / integer(`i`) / unsigned(`u`) / boolean / string、转义、空 tag set、多 field、precision、批量、gzip |
| 查询 | InfluxQL 子集：`SELECT`（投影 / `*` / WHERE / ORDER BY time / LIMIT / OFFSET）、`count`/`mean`/`sum`/`min`/`max`/`first`/`last`、`SHOW *`、`CREATE/DROP DATABASE`、`DROP MEASUREMENT`、`DELETE FROM` |
| 存储 | `data/influxdb.db`（WAL），`databases` + `points`（measurement + tags JSON + fields JSON + 纳秒时间戳） |
| 运行时依赖 | **零第三方依赖**（Python 标准库 + sqlite3；HTTP 帧层复用 `server/s3/http.py`） |
| 对外版本 | `1.8.10`（`X-Influxdb-Version` 响应头；`/health` 同步声明） |
| 默认端口 | `8086`（多项目下每个项目一套端口，见 `docs/config.md`） |
| 客户端验证 | `curl` 8.11；真实 `influxdb` 5.3.2 Python 客户端（临时 venv 安装） |
| 用例 | **185 个进程内用例** + **9 个 e2e**（含 2 条真实 `influxdb` 客户端用例，缺包时 skip）+ **16 条真实环境对比用例（sim 目标通过）** |
| 控制台 | `ui/influxdb/index.js`：只读浏览库 / measurement / tag 与 field 键 / 原始点 |

**适合**：本地开发/测试替身、指标写入与演示、离线环境、把时序数据放在一个可拷走的
`.db` 里、需要 1.8 风格 HTTP 接口但不需要完整 InfluxQL 的场景。

**不适合**：生产高可用、集群/多副本、连续查询（CQ）、retention policy、GROUP BY
聚合、InfluxDB 2.x Flux/`/api/v2`、大规模数据（单写者、单进程、查询全表扫描）。

## 2. 快速开始

### 2.1 启动

```bash
python main.py serve
# 控制台 http://127.0.0.1:8080/ → 设置 → 服务与端口，启动 InfluxDB（默认 8086）
```

数据默认写在当前项目的数据目录：`data/influxdb.db`（连同 `-wal` / `-shm` 一起拷走即可备份）。

### 2.2 写入：line protocol

```bash
curl -i -XPOST 'http://127.0.0.1:8086/write?db=demo' --data-binary \
  'cpu,host=server01,region=us-west usage_idle=92.5,usage_user=7.5,count=3i,ok=true,note="hello" 1465839830100400200'
# HTTP/1.1 204 No Content
# X-Influxdb-Version: 1.8.10
# X-Influxdb-Build: OSS

# 批量多行 + 空行跳过；库不存在自动建库（InfluxDB 1.8 行为）
curl -i -XPOST 'http://127.0.0.1:8086/write?db=demo' --data-binary $'cpu,host=server02,region=us-west usage_idle=88.0,usage_user=12.0,count=4i 1465839830200000000\n\nmem,host=server01 used=1024i 1465839830200000000'
# HTTP/1.1 204 No Content
```

line protocol 规则：

- `measurement[,tag=value...] field=value[,field=value...] [timestamp]`；
- 需转义的字符：measurement 的 `,` 与空格；tag/field key 的 `,` `=` 空格；字符串
  field value 里的 `"` 与 `\`；
- field 类型：`1.0`（float）、`42i`（integer）、`42u`（unsigned，按 integer 存）、
  `true`/`t`/`false`/`f`（boolean）、`"..."`（string）；不支持 `nan`/`inf`；
- 时间戳缺省 = 服务器当前时间（纳秒）；`precision` 取 `ns`（默认，别名 `n`）、`u`
  （别名 `us`）、`ms`、`s`、`m`、`h`；
- **坏行行为**：逐行解析，遇到第一条语法错的行就停——**它之前的行已经写入**（真实
  InfluxDB 1.8 也是逐行写），返回 `400 {"error":"unable to parse '<行>': <原因>"}`，
  错误行与之后的行不写。

### 2.3 查询：SELECT 与聚合

```bash
curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' \
  --data-urlencode 'q=SELECT * FROM cpu ORDER BY time ASC'
# {"results":[{"statement_id":0,"series":[{"name":"cpu","columns":["time","count","host","note","ok","region","usage_idle","usage_user"],
#   "values":[["2016-06-13T17:43:50.1004002Z",3,"server01","hello",true,"us-west",92.5,7.5],
#             ["2016-06-13T17:43:50.2Z",4,"server02",null,null,"us-west",88.0,12.0]]}]}]}

curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' \
  --data-urlencode "q=SELECT count(usage_idle), mean(usage_idle), sum(usage_idle), min(usage_idle), max(usage_idle), first(usage_idle), last(usage_idle) FROM cpu WHERE region = 'us-west'"
# {"results":[{"statement_id":0,"series":[{"name":"cpu","columns":["time","count","mean","sum","min","max","first","last"],
#   "values":[["2016-06-13T17:43:50.1004002Z",2,90.25,180.5,88.0,92.5,92.5,88.0]]}]}]}

# 时间条件：RFC3339 字符串或纳秒整数（等价）
curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' \
  --data-urlencode "q=SELECT usage_idle FROM cpu WHERE host = 'server01' AND time >= '2016-06-13T17:43:50Z' ORDER BY time DESC LIMIT 5"
# {"results":[{"statement_id":0,"series":[{"name":"cpu","columns":["time","usage_idle"],"values":[["2016-06-13T17:43:50.1004002Z",92.5]]}]}]}

# epoch 参数：时间列返回整数（ns/u/ms/s/m/h）
curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' \
  --data-urlencode 'q=SELECT usage_idle FROM cpu LIMIT 1' --data-urlencode 'epoch=ns'
# {"results":[{"statement_id":0,"series":[{"name":"cpu","columns":["time","usage_idle"],"values":[[1465839830100400200,92.5]]}]}]}

# POST + 表单 body 也可以
curl -s -XPOST 'http://127.0.0.1:8086/query' -d 'db=demo&q=SHOW MEASUREMENTS'
```

空结果按 1.8 习惯返回 `{"results":[{"statement_id":0}]}`（没有 `series` 键）。

### 2.4 SHOW 与库表管理

```bash
curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'q=SHOW DATABASES'
# {"results":[{"statement_id":0,"series":[{"name":"databases","columns":["name"],"values":[["demo"]]}]}]}

curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' --data-urlencode 'q=SHOW MEASUREMENTS'
# {"results":[{"statement_id":0,"series":[{"name":"measurements","columns":["name"],"values":[["cpu"],["mem"]]}]}]}

curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' --data-urlencode 'q=SHOW TAG KEYS FROM cpu'
# {"results":[{"statement_id":0,"series":[{"name":"cpu","columns":["tagKey"],"values":[["host"],["region"]]}]}]}

curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' --data-urlencode 'q=SHOW FIELD KEYS FROM cpu'
# {"results":[{"statement_id":0,"series":[{"name":"cpu","columns":["fieldKey","fieldType"],"values":[["count","integer"],["note","string"],["ok","boolean"],["usage_idle","float"],["usage_user","float"]]}]}]}

curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' --data-urlencode 'q=SHOW TAG VALUES FROM cpu WITH KEY = "host"'
# {"results":[{"statement_id":0,"series":[{"name":"cpu","columns":["key","value"],"values":[["host","server01"],["host","server02"]]}]}]}

curl -s -XPOST 'http://127.0.0.1:8086/query' -d 'q=CREATE DATABASE demo2'
# {"results":[{"statement_id":0}]}
curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' --data-urlencode "q=DELETE FROM cpu WHERE host = 'server01'"
# {"results":[{"statement_id":0}]}
curl -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo2' --data-urlencode 'q=DROP MEASUREMENT m'
```

### 2.5 错误形态

```bash
# 坏行：400 + error JSON（之前的 ok 行已写入）
curl -i -s -XPOST 'http://127.0.0.1:8086/write?db=demo' --data-binary $'ok v=1 1\nbadline\nlater v=2 2\n'
# HTTP/1.1 400 Bad Request
# {"error":"unable to parse 'badline': missing fields"}

# 不支持的语法（GROUP BY）：明确 400，不假装成功
curl -i -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=demo' \
  --data-urlencode 'q=SELECT mean(usage_idle) FROM cpu GROUP BY time(1m)'
# HTTP/1.1 400 Bad Request
# {"error":"error parsing query: GROUP BY 未支持（第一版只支持全局聚合与原始点查询，GROUP BY time 留待第二版）"}

# 库不存在 / 缺参数
curl -i -s -G 'http://127.0.0.1:8086/query' --data-urlencode 'db=ghost' --data-urlencode 'q=SELECT * FROM cpu'
# HTTP/1.1 400 Bad Request
# {"error":"database not found: ghost","results":[{"statement_id":0,"error":"database not found: ghost"}]}
curl -i -s 'http://127.0.0.1:8086/query?db=demo'
# HTTP/1.1 400 Bad Request
# {"error":"missing required parameter \"q\""}
```

### 2.6 Web 控制台（只读）

```bash
python main.py serve
# 浏览器打开 http://127.0.0.1:8080/#/influxdb
```

控制台直接读项目数据目录的 `influxdb.db`（与 8086 端口同一个文件），不经过 HTTP 端口；
只读浏览：库列表 → measurement 列表 → tag 键 / field 键（带类型）→ 前 100 个原始点。
写入与管理语句走 `/write` 和 `/query`（控制台的写接口被禁用，返回 405）。

### 2.7 真实 `influxdb` Python 客户端（1.8 API）

`influxdb` 5.3.2 客户端（`pip install influxdb`）可直接连：

```python
from influxdb import InfluxDBClient

client = InfluxDBClient(host="127.0.0.1", port=8086, database="demo")
client.create_database("demo")
client.write_points([
    {"measurement": "cpu", "tags": {"host": "a"},
     "fields": {"usage": 1.5, "count": 3, "ok": True}, "time": 1465839830},
], time_precision="s")
points = list(client.query("SELECT * FROM cpu").get_points())
client.write_points(["disk,host=a used=10i 1465839832000000000"],
                    protocol="line", time_precision="n")
client.get_list_measurements()
client.drop_measurement("cpu")
client.drop_database("demo")
client.close()
```

客户端行为要点：

- 默认 `protocol="json"` 是**客户端侧**先转成 line protocol 再 `POST /write`，服务端只认
  line protocol；`protocol="line"` 原样发送；
- 客户端合法 `time_precision` 是 `n` / `u` / `ms` / `s` / `m` / `h`（`n` = 纳秒，
  服务端把它当 `ns` 别名）；
- `client.ping()` 校验 `GET /ping` 返回 204 并返回 `X-Influxdb-Version`（`1.8.10`）；
- 400 响应会让客户端抛 `InfluxDBClientError`（错误体是 JSON 字符串）。

不装客户端也能用临时 venv 验证（见第 8 节）。

## 3. 协议

### 3.1 HTTP 端点

| 方法 | 路径 | 成功 | 说明 |
|---|---|---|---|
| GET / HEAD | `/ping` | 204 | 无 body，带 `X-Influxdb-Version: 1.8.10`、`X-Influxdb-Build: OSS` |
| GET | `/health` | 200 | `{"name":"influxdb","message":"ready for queries and writes","status":"pass","checks":[],"version":"1.8.10","commit":"sqliteanything"}` |
| POST | `/write` | 204 | 参数 `db`（必填）、`precision`；`u`/`p`/`rp`/`consistency` 接受但忽略 |
| GET / POST | `/query` | 200 | 参数 `db`、`q`（必填）、`epoch`；`u`/`p` 接受但忽略 |

- 复用 `server/s3/http.py` 的 HTTP/1.1 帧层：keep-alive、`Content-Length`、`chunked`、
  `Expect: 100-continue` 都支持；响应恒带 `Content-Length` 与 `Connection`；
- `/write` 支持 `Content-Encoding: gzip`（标准库 `gzip` 解压）；其它编码返回
  `400 {"error":"unsupported content encoding: <enc>"}`；
- `/query` 的 POST 既接受 query string 参数，也接受 `application/x-www-form-urlencoded`
  表单 body；**body 参数优先于 query string**（与 Go `FormValue` 一致）；
- 未知路径 → `404 {"error":"not found: <path>"}`；方法不匹配 → `405 {"error":"method not allowed"}`
  并带 `Allow` 头；
- 单个请求体上限 `max_body`（默认 64 MiB，配置项）；超限由帧层返回 413 JSON。

### 3.2 line protocol 细节

- **空 tag set**：`mem used=1 1` 合法，`tags` 存 `{}`；
- **多 field**：`f1=1.0,f2=2i,f3="a,b",f4=true`（逗号在字符串里不切分）；
- **转义**：反斜杠让下一个字符按字面处理（`\,` `\ ` `\=` `\"` `\\`）；反斜杠后若是
  普通字符则**保留反斜杠**（如 `path=C:\temp` 的 tag 值原样保留 `\`），与 Influx 一致；
  字符串 field value 只反解 `\"` 与 `\\`；
- **字符串里的空格**：`note="hello world" 123` 不会被当作时间戳分隔符；
- **时间戳**：整数（可负），乘 precision 倍数得到纳秒；非整数（`1.5` / `abc`）→ 400；
- **重复 field key**：同一行后写的覆盖先写的；**重复 tag key** 同理。

### 3.3 存储语义

- 一个点 = measurement + tag set + 纳秒时间戳；
- **同 series 同时间戳再写 = 合并 field set**（新 field 覆盖同名旧值，其它 field 保留）；
  tag 顺序无关（`a=1,b=2` 与 `b=2,a=1` 是同一 series）；
- **写不存在的库自动建库**（空 body 或全坏行也一样先建库，InfluxDB 1.8 行为）；
- field 类型按 JSON 值保留：`float` / `integer` / `boolean` / `string`
  （`42u` 按 integer 存，`SHOW FIELD KEYS` 报 `integer`，见第 5 节）；
- `DROP DATABASE` 同时删库与它的点；`DROP MEASUREMENT` 幂等删该 measurement 的全部点；
- `DELETE FROM m [WHERE ...]` 物理删除匹配的点（真实 InfluxDB 是 tombstone 逻辑删除）。

### 3.4 查询结果形状与时间

- 顶层 `{"results":[{"statement_id":0, ...}]}`；带数据的语句在 result 里加
  `{"series":[{"name":..., "columns":[...], "values":[[...]]}]}`；
- 空结果：`{"results":[{"statement_id":0}]}`（无 `series` 键）；
- `SELECT` 结果第一列恒为 `time`：默认 RFC3339Nano UTC 字符串（小数尾零去掉，
  如 `2016-06-13T17:43:50.1004002Z`）；`epoch=ns|u|ms|s|m|h` 时返回整数；
- `SELECT *` 的列 = `time` + 所有出现过的 tag 键与 field 键按字典序；显式投影按写法顺序；
  某行缺某列 → JSON `null`；
- 聚合（无 GROUP BY）返回**一行**，`time` = `1970-01-01T00:00:00Z`（`epoch` 下为 0）；
  唯一例外：`first()` / `last()` 的 `time` 是选中点的真实时间（Influx 语义）；
- 列名：裸聚合用函数名（`count` / `mean` / ...），`AS` 别名覆盖；`count(*)` 展开成
  `count_<field>`（只有一个 field 且有别名时用别名）。

### 3.5 多语句

`q` 可以用 `;` 分隔多条语句（字符串/引号内的 `;` 不算），`statement_id` 从 0 递增。
解析阶段任一条语法错 → 整个请求 400、**一条都不执行**；执行阶段第 i 条出错 →
返回 400，body 带 `error` 与已完成的结果 + 第 i 条的 `{"statement_id": i, "error": ...}`。

## 4. 接口清单

### 4.1 HTTP 端点

见 3.1。所有响应（含错误）都带 `X-Influxdb-Version: 1.8.10` 与 `X-Influxdb-Build: OSS`。

### 4.2 InfluxQL 语句

| 语句 | 说明 |
|---|---|
| `CREATE DATABASE <name>` | 库已存在 → 400 `database already exists: <name>`；不支持 `WITH ...` 子句 |
| `DROP DATABASE <name>` | 库不存在 → 400 `database not found: <name>` |
| `DROP MEASUREMENT <m>` | 库不存在 → 400；measurement 不存在 → 幂等成功 |
| `DELETE FROM <m> [WHERE ...]` | 物理删点；WHERE 支持 tag / field / time 条件 |
| `SHOW DATABASES` | `columns: ["name"]`，库名升序 |
| `SHOW MEASUREMENTS [LIMIT n] [OFFSET n]` | `columns: ["name"]`；只列有数据的 measurement |
| `SHOW TAG KEYS [FROM m] [LIMIT/OFFSET]` | `columns: ["tagKey"]`；不给 FROM 时每个 measurement 一个 series |
| `SHOW FIELD KEYS [FROM m] [LIMIT/OFFSET]` | `columns: ["fieldKey","fieldType"]`；type ∈ float / integer / boolean / string |
| `SHOW TAG VALUES [FROM m] WITH KEY = "k"` | `columns: ["key","value"]`；也支持 `WITH KEY IN ("a","b")` |
| `SELECT <列表> FROM <m> [WHERE ...] [ORDER BY time ASC\|DESC] [LIMIT n] [OFFSET n]` | 见下 |

`SELECT` 列表项：`*`、字段名、tag 名、`time`（不重复输出）、聚合函数、`AS 别名`。

WHERE 条件：`<列> <op> <字面量>`，多条用 `AND` 连接；`op` ∈ `= != <> > >= < <=`；
字面量：单引号字符串、双引号标识符（宽容当字符串）、整数/浮点、`true`/`false`。
`time` 比较右值：RFC3339 字符串（`'2016-06-13T17:43:50.1004002Z'`、日期、带时区偏移）、
纳秒整数（`1465839830100400200`）或纯数字字符串。非 time 列与字面量类型不同时按「不匹配」
处理（不报错）。tag 与 field 可以比较（tag 值是字符串）。

关键字大小写不敏感；标识符大小写敏感；`"带空格 的名字"` 用双引号；`FROM` 不接受
`db.rp.m` 限定名。

### 4.3 聚合函数

| 函数 | 结果列 | 说明 |
|---|---|---|
| `count(f)` / `count(*)` | `count` / `count_<field>` | 非 null 值的行数；`*` 按出现过的 field 展开 |
| `mean(f)` | `mean` | 数值字段平均，float |
| `sum(f)` | `sum` | 整数求和仍为整数 |
| `min(f)` / `max(f)` | `min` / `max` | 数值字段 |
| `first(f)` / `last(f)` | `first` / `last` | 最早/最晚时间点的值，`time` 列 = 该点时间 |

聚合与裸字段（`time` 除外）混用 → 400 `mixing aggregate and non-aggregate queries is not supported`；
非数值字段做 `mean/sum/min/max` → 400；空数据 → 空结果（无 series）。

### 4.4 控制台 API（`/api/influxdb/*`，只读）

| 方法 | 路径 | 返回 |
|---|---|---|
| GET | `/api/influxdb/overview` | 库列表（点数/measurement 数）、合计、数据文件名与大小 |
| GET | `/api/influxdb/measurements?db=<db>` | 该库 measurement 列表（点数、tagKeys、fieldKeys+type） |
| GET | `/api/influxdb/points?db=<db>&measurement=<m>&limit=50&offset=0&order=asc\|desc` | 分页原始点（time / timeText / tags / fields） |

只支持 GET（其它方法 405）；服务未启动时这些接口返回 503（由控制台统一守卫拦截）。

## 5. 未支持与降级

### 5.1 GROUP BY（第一版不做，留待第二版）

- `GROUP BY time(...)` / `GROUP BY tag` / `GROUP BY *` → **400**
  `error parsing query: GROUP BY 未支持（第一版只支持全局聚合与原始点查询，GROUP BY time 留待第二版）`；
- 第二版实现建议：`GROUP BY time(interval[, offset])` 在引擎层按 `time_ns // interval`
  分桶，对每个桶跑现有 `_aggregate_series`，结果按桶时间排序，空桶按 1.8 习惯补
  `null` 行；`GROUP BY tag` 按 tag 值分组，每组一个 series（`tags: {k: v}`）。当前
  存储模型（`points(db, measurement, tags, fields, time_ns)` + 索引
  `(db, measurement, time_ns)`）足以支撑，不需要改表。

### 5.2 其它未支持的 InfluxQL

| 能力 | 行为 |
|---|---|
| `SHOW SERIES` / `SHOW RETENTION POLICIES` / `SHOW STATS` / `SHOW USERS` / `SHOW GRANTS` | 400 `SHOW ... 未支持` |
| `CREATE/DROP RETENTION POLICY`、`ALTER DATABASE`、`SELECT ... INTO` | 400 |
| `DROP SERIES` / `DROP SHARD` | 400 |
| `OR` 条件、括号分组、正则 `=~` / `!~` / `/.../` | 400 |
| 子查询、`JOIN`、`SLIMIT` / `SOFFSET`、`TZ(...)` | 400 |
| 函数：`median` / `distinct` / `percentile` / `derivative` / `now()` 等 | 400 `不支持的函数 xxx()` |
| `ORDER BY` 非 `time` 列 | 400 |
| `FROM db.rp.m` 限定名、`WITH MEASUREMENT` | 400 |
| 连续查询（CQ）、订阅（SUBSCRIBE）、`/api/v2`、Flux | 404（未实现该路径） |

### 5.3 鉴权 / TLS / 集群

- **鉴权**：`u` / `p` 参数接受但**忽略**（无用户体系）；`/query` 的 `u`/`p` 也不校验；
- **无 TLS**：纯 HTTP，默认只监听 `127.0.0.1`，别暴露公网；
- **单进程单写者**：无集群、无副本、无 retention policy（所有数据留在库里）。

### 5.4 与真实 InfluxDB 1.8 的行为差异（刻意或暂未实现）

| 项 | 真实 1.8 | 本实现 |
|---|---|---|
| 语句级错误的状态码 | 部分错误 HTTP 200 + `results[].error` | **一律 400** + 顶层 `error`（并附 `results`） |
| 不支持语法 | 部分被支持（GROUP BY、正则、SHOW SERIES 等） | 明确 400 |
| `DELETE FROM` | tombstone 逻辑删除（查询过滤掉） | 物理删除，磁盘空间立即可回收 |
| field type 冲突 | 拒绝写入（400 `field type conflict`） | 不校验，后写覆盖先写；`SHOW FIELD KEYS` 报最后一个值的类型 |
| unsigned `u` | 1.8.x 支持 unsigned 类型 | 按 integer 存；`SHOW FIELD KEYS` 报 `integer` |
| `_internal` 库 | 恒存在 | 不存在；`SHOW DATABASES` 只列用户建的库 |
| `SHOW MEASUREMENTS` | 空 measurement 也保留元数据直到重建 | 只列**有数据点**的 measurement |
| `SELECT *` 列顺序 | time + 按字典序 | 相同 |
| `WHERE` 类型不匹配 | 可能报错 | 按不匹配处理（空结果） |
| 重复 tag / field key | 报错或未定义 | 后写覆盖先写 |
| 时间戳溢出 / 超范围 | 报错 | Python 整数不溢出，超范围 RFC3339 格式化会抛错 → 500（未测） |
| `SHOW TAG VALUES` 排序 | key, value 升序 | 相同 |
| 空 body 写入 | 204（无点写入） | 204（并自动建库） |

## 6. 技术架构

### 6.1 分层

```text
server/influxdb/
  lineprotocol.py  line protocol 词法/语法 → Point(measurement, tags, fields, time_ns)
  query.py         InfluxQL 迷你词法/语法 → AST（Select/Show*/Create*/Drop*/DeleteFrom）
  engine.py        SQLite 存储 + InfluxQL 执行（SHOW / SELECT / 聚合 / 管理语句）+ 控制台只读查询
  api.py           HTTP 路由与响应编码（/ping /health /write /query、gzip、epoch、错误体）
  core.py          InfluxDBMiddleware + InfluxDBHandler（连接循环、每连接一个 InfluxEngine）
server/console/influxdb.py   控制台只读 API（直接读 influxdb.db）
ui/influxdb/index.js         控制台只读页面
```

- `lineprotocol.py` / `query.py` 不依赖 sqlite；`engine.py` 不依赖 HTTP；`api.py` 只依赖
  引擎与帧层（`server/s3/http.py`，与 Nacos/控制台同一份实现，不新增 HTTP 解析器）；
- 表结构（`PRAGMA user_version=1`）：

  ```sql
  databases(name TEXT PRIMARY KEY, created_ns INTEGER NOT NULL)
  points(id INTEGER PRIMARY KEY AUTOINCREMENT,
         db TEXT NOT NULL, measurement TEXT NOT NULL,
         tags TEXT NOT NULL,        -- JSON 对象，键排序
         fields TEXT NOT NULL,      -- JSON 对象（保留 int/float/bool/string）
         time_ns INTEGER NOT NULL,
         UNIQUE(db, measurement, tags, time_ns))
  CREATE INDEX idx_influx_points_lookup ON points(db, measurement, time_ns)
  ```

### 6.2 一次 `/write` 的生命周期

1. 帧层读完 body（`Content-Length` / `chunked`）→ 校验 `db`、`precision`；
2. `Content-Encoding: gzip` 时解压；body 必须 UTF-8；
3. `ensure_database(db)`：库不存在先建（0 个点或后续坏行也建）；
4. `parse_batch()` 逐行解析：跳过空行，遇到第一条错误行停下返回
   `(已解析的点, LineProtocolError)`；
5. 已解析的点在一个事务里写入（同 series 同时间戳合并 fields）；有错误 → 400 JSON，
   否则 204。

### 6.3 并发与连接

- `Server`（`server/daemon.py`）负责 accept，每连接一个线程一个 `InfluxDBHandler`；
- 每个 handler 持有自己的 `InfluxEngine`（一条 sqlite3 连接，WAL + `busy_timeout=5000`
  + `BEGIN IMMEDIATE` 事务重试），连接关闭即关；
- 写事务全部走 `BEGIN IMMEDIATE`，单写者；读查询与写并发由 WAL 处理；
- 控制台每个请求临时开一个引擎读同一个文件（同样 WAL），不经过 8086 端口；
  服务未启动时控制台接口被 503 守卫拦住；
- keep-alive 连接上可连续处理多个请求（`HttpConnection` 负责切帧）。

### 6.4 查询执行

- `_matching_rows(db, measurement, where)`：按 `(db, measurement)` 取行（`ORDER BY
  time_ns, id`），在 Python 里套 WHERE 条件（整数纳秒比较避免 float 精度丢失）；
- 原始 SELECT：投影/通配 → ORDER BY（反向）→ OFFSET/LIMIT → 格式化时间；
- 聚合 SELECT：校验不混用裸字段 → 逐列计算 → 单行结果；
- 性能取舍见 `engine._load_rows` 的 `# ponytail:` 注释：全表扫 measurement 后在
  Python 过滤，数据量到百万级时把 time 范围下推成 SQL `BETWEEN` 并给查询加索引。

## 7. 运维

- **配置**：`projects[].services.influxdb`，选项只有 `max_body`（默认 67108864 字节）；
  `port` 默认 8086，`enabled` 控制是否随 `serve` 自启动；数据文件固定为项目数据目录的
  `influxdb.db`（可用 `path` 覆盖，仅代码/测试用）。
- **备份/迁移**：停服后拷走 `influxdb.db`（连同 `-wal` / `-shm`）。
- **多项目**：每个项目独立 `data/` 与端口，互不影响（`docs/config.md`）。
- **日志**：`server.verbose=true` 时每个请求打一行
  `[influxdb] GET /query -> 200`；连接/断开日志由 daemon 统一打印。
- **打包**：`scripts/build_release.py` 的 `HIDDEN_IMPORTS` 与冒烟服务列表已包含
  `server.influxdb` / `influxdb`。

## 8. 测试与覆盖

### 8.1 运行

```bash
python -m unittest discover -s tests/influxdb -t .    # 进程内用例（185）
python -m unittest tests.e2e.test_influxdb -v         # e2e（9，其中 2 条缺 influxdb 包时 skip）
SQLITEANY_E2E_TARGET=sim python -m unittest tests.realenv.test_influxdb -v   # 对比用例 sim 目标（16）
```

用临时 venv 跑真实 `influxdb` 客户端用例（Windows 路径示例）：

```bash
python -m venv C:/Users/Administrator/AppData/Local/Temp/influx_venv
C:/Users/Administrator/AppData/Local/Temp/influx_venv/Scripts/python.exe -m pip install influxdb
C:/Users/Administrator/AppData/Local/Temp/influx_venv/Scripts/python.exe -m unittest tests.e2e.test_influxdb -v
# Ran 9 tests ... OK（无 skip，InfluxDBClientE2E 两条都跑）
```

### 8.2 用例分布

| 文件 | 条数 | 覆盖 |
|---|---:|---|
| `tests/influxdb/test_lineprotocol.py` | 30 | 四种 field 类型、bool 变体、转义、空 tag、精度与别名、空行、坏行、批量前缀 |
| `tests/influxdb/test_query.py` | 44 | 全部支持语句的 AST、缺省值、引号/分号、20+ 条明确拒绝的语法 |
| `tests/influxdb/test_engine.py` | 65 | 库表管理、写入合并、SELECT/WHERE/时间/ORDER/LIMIT、聚合、SHOW、时间格式、控制台只读查询 |
| `tests/influxdb/test_http.py` | 46 | `/ping` `/health` `/write` `/query` 全路径、gzip、HTTP 错误、多语句、keep-alive、控制台 API |
| `tests/e2e/test_influxdb.py` | 9 | 真子进程 + 真端口：重启持久化、连接日志、gzip、坏行；真实 `influxdb` 5.3.2 客户端两条 |
| `tests/realenv/test_influxdb.py` | 16 | 同族双目标用例（sim 目标 16/16 通过；真实容器未在本机跑，见 `docs/realenv/influxdb.md`） |

### 8.3 已验证的行为

- `curl`（第 2 节的请求/响应即实测输出）；
- `influxdb` 5.3.2：`ping()` / `create_database` / `write_points`（dict + `time_precision="s"`）/
  `write_points(protocol="line", time_precision="n")` / `query().get_points()` / `.raw` /
  `get_list_measurements` / `get_list_database` / `drop_measurement` / `drop_database` /
  400 抛 `InfluxDBClientError`；
- 原始 HTTP：keep-alive 复用连接、gzip 请求体、非法 UTF-8、未知路径 404、方法 405；
- 重启 `serve` 后数据仍在（WAL 落盘）。

### 8.4 未覆盖

- 真实 InfluxDB 1.8 容器对比（本机 Docker 守护进程不可用，`real` 目标会 SkipTest；
  用例写法与其它中间件一致，有 Docker 的机器可直接 `SQLITEANY_E2E_TARGET=real` 跑）；
- GROUP BY、连续查询、retention policy（未实现，见第 5 节）；
- 大时间跨度（超出 `datetime` 年份 1–9999）与超大 field 值；
- 并发写压力测试（仅顺序单连接用例）。

## 9. 性能与容量

单进程内存引擎（`InfluxEngine(":memory:")`）实测（脚本输出，仅供量级参考）：

| 操作 | 数据量 | 耗时 | 换算 |
|---|---:|---:|---:|
| line protocol 解析 | 5000 行 | 62.8 ms | ~80k 点/秒 |
| 写入（事务合并） | 5000 点 | 35.2 ms | ~142k 点/秒 |
| SELECT（全 measurement 扫描 + WHERE + ORDER + LIMIT 100） | 5000 点 | 19.7 ms | — |
| 聚合 count/mean（全扫描） | 5000 点 | 19.6 ms | — |

文件库 + HTTP 往返会慢一些（走真 socket / WAL）；按 README 的边界（万级数据、
百级到千级 QPS）使用。数据量大时先加时间范围条件（`WHERE time >= ...`）。

## 10. 与真实 InfluxDB 的差异清单

1. 错误状态码统一 400（真实部分 200 + `results[].error`）；
2. `DELETE` 物理删除（真实 tombstone）；
3. 不做 field type conflict 校验，`u` 按 integer 存，`SHOW FIELD KEYS` 不报 `unsigned`；
4. 无 `_internal` 库，`SHOW MEASUREMENTS` 不保留空 measurement；
5. 不支持 GROUP BY / 正则 / 子查询 / SHOW SERIES / CQ / RP / 鉴权 / TLS / 集群；
6. 不支持 `/write` 的 `Content-Encoding` 除 gzip/identity 外的编码（真实也不支持）；
7. `/query` 的 `epoch` 不支持 `ns` 之外的 `µ` 之外别名（接受 `u` / `us`）；非法 epoch 400；
8. 无 `X-Request-Id` 等真实响应头（只带版本头与 `Allow`）；
9. 并发写串行化（单写者），无查询超时/取消。

## 11. 扩展指南

### 11.1 新增一个 InfluxQL 语句 / 函数

1. `server/influxdb/query.py`：加 AST 类（`@dataclass`）+ 在 `_Parser.parse_statement`
   （或 `parse_select_item` / `parse_show`）里解析；不支持的兄弟语法继续显式抛 `QueryError`；
2. `server/influxdb/engine.py`：在 `execute_statement` 分派并实现，返回要并进
   `results[i]` 的字段（`{"series": [...]}` 或 `{}`）；出错抛 `InfluxError`；
3. `tests/influxdb/test_query.py` 补 AST/拒绝用例，`test_engine.py` 补行为用例，
   `tests/realenv/test_influxdb.py` 只加真实 1.8 也支持的行为；
4. `docs/influxdb.md` 第 4 节清单 + 第 5 节缺口同步。

### 11.2 第二版：GROUP BY time

1. `query.py`：`GROUP BY` 子句解析成 `group_by: list[(kind, expr, interval_ns, offset_ns)]`；
2. `engine.py`：`_select` 检测 `group_by` 走分桶路径（按 `(interval_ns 整除, tags)`
   分组），复用 `_aggregate_series` 的聚合逻辑，空桶补 null；
3. 返回每个桶一个 `series`（带 `tags` 分组键，若按 tag 分组），`time` 为桶起点；
4. 测试：`tests/influxdb/test_engine.py` 加桶边界/空桶/offset 用例；e2e 加一条；
5. 文档第 5.1 节改成已支持，completeness 更新。

### 11.3 新增中间件控制台

按 `ui/influxdb/index.js` 的模式：`api.get("/api/influxdb/...")` → `drawFrame()` 骨架 →
列表/详情；后端在 `server/console/influxdb.py` 加只读路由，并在
`server/console/api.py` 的 `_SERVICE_ROUTES` 里登记（服务未启动时自动 503）。

## 12. FAQ / 排错

**Q：`POST /write` 返回 400 `unable to parse '<行>': missing fields`？**
A：该行没有 field（只有 measurement/tags），或 field 之间用了空格而不是逗号。错误行
之前的行已经写入（Influx 行为），修正后重发剩余行即可。

**Q：时间列怎么是字符串而不是数字？**
A：InfluxDB 1.8 默认返回 RFC3339 字符串；要数字加 `&epoch=ns`（或 `s`/`ms`/`u`/`m`/`h`），
Python 客户端可 `query(..., epoch="s")`。

**Q：`SELECT ... GROUP BY time(1m)` 报 400？**
A：第一版不支持 GROUP BY（见 5.1），先改用全局聚合或 `WHERE time >= ...` 分段发多次查询。

**Q：`CREATE DATABASE my-db` 报 `error parsing query: found -, ...`？**
A：InfluxQL 标识符带 `-` 需要双引号：`CREATE DATABASE "my-db"`；或直接用下划线命名。
（`/write?db=my-db` 的 `db` 参数不受此限制。）

**Q：写进去后 `SHOW MEASUREMENTS` 看不到？**
A：只列有数据点的 measurement；写入坏行时错误行和之后的行不会写，检查 `/write` 的响应。

**Q：`influxdb` Python 客户端报 `Invalid time precision`？**
A：客户端只接受 `n`/`u`/`ms`/`s`/`m`/`h`（没有 `ns`），服务端把 `n` 当 `ns` 处理。

**Q：控制台 InfluxDB 页面显示「服务未启动」？**
A：控制台数据接口受 `_guard_running` 守卫，先在「设置 → 服务与端口」启动 InfluxDB（8086）。

**Q：数据在哪？怎么备份？**
A：`<项目数据目录>/influxdb.db`（WAL）；停服后连 `-wal` / `-shm` 一起拷走。
