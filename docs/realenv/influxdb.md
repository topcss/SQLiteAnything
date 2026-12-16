# InfluxDB 真实环境对齐（realenv / influxdb）

对照目标：真实 **InfluxDB 1.8.10** 容器（`realenv/docker-compose.yml` 的 `influxdb` 服务，
`influxdb:1.8.10`，宿主机端口 `18086 → 8086`）与 SQLiteAnything 模拟层
（`services.influxdb`，默认 8086）。

## 用例

`tests/realenv/test_influxdb.py`（`InfluxDBParity`，`KINDS = ["influxdb"]`，16 条）：

| 用例 | 断言内容 |
|---|---|
| `test_ping` | `GET /ping` → 204、空 body、带 `X-Influxdb-Version` |
| `test_write_and_select_roundtrip` | 批量写入四种 field 类型 + 空行；`SELECT * ORDER BY time ASC` 列名集合与每行值 |
| `test_escaping_and_empty_tag_set` | measurement/tag/string 转义往返；空 tag set 的点 |
| `test_precision_seconds` | `precision=s` 时间戳换算 |
| `test_field_types_and_field_keys` | `SHOW FIELD KEYS` 的 `fieldKey`/`fieldType` 四类型 |
| `test_where_filter_and_order_limit` | tag `=` / `!=`、`time >=` 整数、`ORDER BY time DESC LIMIT 1` |
| `test_aggregates` | `count/mean/sum/min/max`、`first`/`last` 的值与 `time`（0 与选中点时间） |
| `test_epoch_parameter` | `epoch=ns` / `epoch=s` 返回整数时间 |
| `test_show_measurements_and_tag_keys` | `SHOW MEASUREMENTS`、`SHOW TAG KEYS FROM`、`SHOW TAG VALUES ... WITH KEY = "host"` |
| `test_show_databases_contains_db` | `SHOW DATABASES` 含新建库 |
| `test_empty_result_shape` | 空结果 `results[0]` 无 `series`（`SELECT` 与 `count()`） |
| `test_delete_and_drop_measurement` | `DELETE FROM ... WHERE tag`、`DROP MEASUREMENT` 后查询与 `SHOW MEASUREMENTS` 为空 |
| `test_drop_database` | `DROP DATABASE` 后 `SHOW DATABASES` 不含该库 |
| `test_bad_line_returns_400` | 坏行 400 + `unable to parse`；前缀行已写入，后续行未写 |
| `test_write_missing_db_is_400` | 缺 `db` 的 `/write` → 400 + `error` |
| `test_post_query_form_body` | `POST /query` 表单 body（`q=...&db=...`） |

只属于模拟层边界的断言（`GROUP BY` / 不支持函数 → 400、gzip 写入、控制台 API）留在
`tests/influxdb` 与 `tests/e2e`，不进对比套件。

用例约定：每个用例建唯一的库（`self.prefix.replace("-", "_") + "_<suffix>"`），
`addCleanup` 里 `DROP DATABASE`；`realenv/check_clean.py` 增加了 `check_influxdb`，
发现 `parity_` 前缀残留库会报错。

## 运行

```bash
# 模拟层（本机可跑）
SQLITEANY_E2E_TARGET=sim python -m unittest tests.realenv.test_influxdb -v

# 真实容器（需要 Docker 守护进程可用 + 拉得到 influxdb:1.8.10 镜像）
docker compose -f realenv/docker-compose.yml up -d influxdb
SQLITEANY_E2E_TARGET=real python -m unittest tests.realenv.test_influxdb -v

# 差异矩阵（只跑 influxdb）
python -m tests.realenv.run_compare --only influxdb --json realenv/influxdb-compare.json
```

## 本次结果（2026-12-16）

- **sim 目标**：16/16 通过（`Ran 16 tests ... OK`）。
- **real 目标**：本机 Docker 守护进程不可用（`docker ps` 无法连接），真实容器未启动，
  `real` 目标会整类 `SkipTest`；未产出 real 侧对照结果，**不声称与真实 1.8.10 完全一致**。

## 已知差异（真实 1.8.10 很可能表现不同、但用例刻意不比较的点）

1. 错误状态码：模拟层语句级错误统一 400 + 顶层 `error`；真实 1.8 有些是 200 +
   `results[].error`。
2. `DELETE FROM` 语义：真实是 tombstone 逻辑删除，模拟层物理删除（查询结果一致）。
3. `SHOW MEASUREMENTS` 对空 measurement：真实可能保留元数据，模拟层只列有点的。
4. field type conflict：真实拒绝写入（400），模拟层后写覆盖先写。
5. `unsigned u`、`_internal` 库、`GROUP BY`、`SHOW SERIES`、连续查询、鉴权不比较。

有 Docker 的机器跑完 `run_compare` 后，把 real 侧差异补进本节，并按需调整
`tests/realenv/test_influxdb.py` 的断言。
