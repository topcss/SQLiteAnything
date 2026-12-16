# Memcached 真实环境对齐

## 真实环境与用例数

- 真实镜像：`memcached:1.6-alpine`（`realenv/docker-compose.yml` 中映射到宿主机 `11212`）
- 端点：`realenv/endpoints.py` 的 `MEMCACHED_PORT`（可用 `SQLITEANY_REAL_MEMCACHED_PORT` 覆盖）
- 对比用例：`tests/realenv/test_memcached.py`，共 **20** 条，只用原始 socket 报文，不依赖第三方客户端
- 本次验证：`SQLITEANY_E2E_TARGET=sim python -m unittest tests.realenv.test_memcached -v` → 20 条全部通过；
  真实容器未在本机启动，`real` 目标按既有 `ParityCase` 约定在端点不可达时整组跳过。

## 覆盖范围（仅协议/客户端可观察行为）

- 基础读写：`set`/`get`/`gets` 多 key、`flags` 原样回传、二进制值、`delete`
- 存储语义：`add`/`replace`/`append`/`prepend`、保留 flags/exptime、`noreply`
- CAS：`gets` 返回唯一值、成功/冲突/缺失、写后唯一值递增
- 计数：`incr`/`decr` 64 位无符号回绕与下溢钳 0、非数字/非法 delta 错误文案、`noreply`
- 过期：相对秒、0 永不过期、30 天分界（>30 天按绝对 unix 时间）、`touch`、`flush_all` 立即
- 错误路径：key 超长/非法 header、坏数据块、`delete key time` 用法错误、超长行断开、`quit`
- 元命令：`version` 格式、`stats` 基础键与 `stats reset`
- 明确不对比：二进制协议、UDP、SASL、`stats items/slabs` 细节（见 `docs/memcached.md` 第 5 节）

## 差异与处理

| 现象 | 真实 Memcached 1.6 | 模拟层行为 | 处理 |
|---|---|---|---|
| 未知命令 / 空行 | `ERROR` | `ERROR` | 一致 |
| 存储命令参数非法 | `CLIENT_ERROR bad command line format` | 同 | 一致 |
| 数据块结尾非 CRLF | `CLIENT_ERROR bad data chunk` | 同 | 一致 |
| `incr/decr` 非数字 | `CLIENT_ERROR cannot increment ...` | 同 | 一致 |
| `delete key 10` | 1.6 已移除延迟参数，返回用法错误 | 同 | 一致 |
| 超长命令行（无换行 >1024B） | 断开连接 | 同 | 一致 |
| 二进制协议魔数 `0x80` | 真实支持二进制协议 | 直接断开 | documented gap |
| `stats items/slabs/sizes/conns` | 真实返回细节 | 返回 `ERROR` | documented gap |

## 实现要点（对照修复）

- 存储/读取/CAS/计数/过期命令集中在 `server/memcached/core.py`，语义落在
  `server/memcached/engine.py`（SQLite 事务、CAS 自增、惰性过期、延迟 `flush_all`）。
- 错误文案集中在 `server/memcached/protocol.py`，与上面 20 条对比用例逐字对齐。
- 明确不支持的能力写在 `docs/memcached.md` 第 5 节，不静默假装成功。

## 遗留与 documented gap

- 二进制协议、UDP、SASL/TLS、内存上限/LRU 淘汰、`stats` 细节（items/slabs/sizes/conns）
- 真实容器在本机未启动，`real` 侧对比等待有 Docker 环境时补跑；用例按 1.6 协议文档编写，
  两侧共用同一套断言。
