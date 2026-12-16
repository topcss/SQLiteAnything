# Memcached 兼容中间件（SQLiteAnything / memcached）

> **配置/入口**：`serve` 只读 `config.jsonc`（多项目），端口与选项在
> `projects[].services.memcached` 或 Web 设置页里配置；字段说明见 [config.md](config.md)。

> 用单个 SQLite 文件实现的 Memcached 1.6 文本协议兼容服务。`pymemcache` 或任意
> Memcached 文本协议客户端无需改代码即可连接，默认端口 11211。

- 文档版本：v1（对应代码 commit：新增 memcached 组件）
- 模块入口：`python main.py serve`
- 代码目录：[server/memcached/](../server/memcached/)
- 测试目录：[tests/memcached/](../tests/memcached/)、[tests/e2e/test_memcached.py](../tests/e2e/test_memcached.py)、[tests/realenv/test_memcached.py](../tests/realenv/test_memcached.py)

---

## 1. 概览

| 项目 | 内容 |
|---|---|
| 定位 | Memcached 文本协议的**服务端实现**，数据落 SQLite 单文件（WAL） |
| 协议 | Memcached 文本协议（1.6 语义），TCP 11211；不做二进制协议/UDP |
| 命令数 | 16 条（含 `noreply` 变体与 `stats reset`） |
| 存储 | 一个 `memcached.db`，WAL 模式；`items` + `meta` 两张表 |
| 依赖 | 运行零第三方依赖；e2e 测试需要 `pymemcache` 4.0.0 |
| 用例 | 进程内 49 个（原始 socket 手写报文）+ e2e 7 个（pymemcache）+ 对比 20 个 |
| 适用 | 单机、开发/测试环境、本地缓存、把 Memcached 当"基础设施之一"而非核心集群 |
| 不适用 | 需要二进制协议、UDP、SASL/TLS、`stats items/slabs` 细节、内存淘汰/LRU 语义、超高写入 QPS 的场景 |

**一句话**：把 Memcached 的文本协议命令语义搬到进程里，底下换成 SQLite 文件，
省掉一个必须安装、监控、升级的内存缓存服务。

---

## 2. 快速开始

### 2.1 启动

```bash
python main.py serve
```

在 `config.jsonc` 的 `projects[].services.memcached` 里启用（或在 Web 设置页「服务与端口」打开）：

```jsonc
"memcached": { "enabled": true, "port": 11211 }
```

启动日志示例：

```
[INFO] memcached 兼容服务已监听 127.0.0.1:11211
[INFO] 数据文件: .../data/memcached.db
```

常用配置：

| 配置键 | 默认 | 说明 |
|---|---|---|
| `projects[].services.memcached.port` | `11211` | Memcached 文本协议端口 |
| `server.bind` | `127.0.0.1` | 监听地址；局域网访问用 `0.0.0.0` |
| `projects[].data` | `data` | 项目数据目录，文件为 `<data>/memcached.db` |
| `projects[].services.memcached.max_value_bytes` | `1048576` | 单条 value 上限（1 MiB） |

### 2.2 用 pymemcache

```python
from pymemcache.client.base import Client

c = Client(("127.0.0.1", 11211), default_noreply=False)
c.set("user:1", "张三".encode("utf-8"), expire=60, flags=7)
print(c.get("user:1"))                  # b'张三'
print(c.get_many(["user:1", "missing"]))
print(c.incr("counter", 1))
c.touch("user:1", 120)
c.close()
```

### 2.3 手写原始报文（python socket）

```python
import socket

s = socket.create_connection(("127.0.0.1", 11211))
s.sendall(b"set demo:key 7 0 5\r\nhello\r\n")
print(s.recv(1024))                     # b'STORED\r\n'
s.sendall(b"gets demo:key\r\n")
# b'VALUE demo:key 7 5 1\r\nhello\r\nEND\r\n'
print(s.recv(1024))
s.sendall(b"quit\r\n")
```

`nc` 也可以（注意必须发 `\r\n`，`-C` 在新版 netcat 可用）：

```bash
printf 'set k 0 0 3\r\nabc\r\nget k\r\nquit\r\n' | nc 127.0.0.1 11211
```

### 2.4 不装客户端也能验证

```python
import socket
s = socket.create_connection(("127.0.0.1", 11211))
s.sendall(b"version\r\n")
print(s.recv(1024))                     # b'VERSION 1.6.0-sqlite\r\n'
```

---

## 3. 协议

### 3.1 版本与范围

| 协议 | 支持情况 | 说明 |
|---|---|---|
| Memcached 文本协议 | 支持 | 行命令 + `\r\n<data>\r\n` 数据块；接受 `\r\n` 与裸 `\n` 行结束 |
| 二进制协议 | 不支持 | 收到首字节 `0x80` 直接断开（不解析、不回复） |
| UDP | 不支持 | 只监听 TCP |
| SASL | 不支持 | 无认证命令 |

服务声明的版本是 `VERSION 1.6.0-sqlite`（`version` 命令与 `stats` 的 `version` 一致），
按 1.6 文本协议语义实现；`-sqlite` 后缀用于标识兼容实现。

### 3.2 命令格式

- 命令行以 `\r\n` 结束（也接受裸 `\n`），按空格分词，命令名**大小写敏感**（大写 `GET` 返回 `ERROR`）。
- 存储命令带数据块：

  ```
  <set|add|replace|append|prepend> <key> <flags> <exptime> <bytes> [noreply]\r\n
  <data block>\r\n

  cas <key> <flags> <exptime> <bytes> <cas unique> [noreply]\r\n
  <data block>\r\n
  ```

- `noreply` 出现在协议规定的位置时，服务端对该命令**不发送任何字节**（包括错误结果）。
- key 规则：1–250 字节，不含空格与控制字符（`0x00–0x20`、`0x7F`）；不满足返回
  `CLIENT_ERROR bad command line format`。
- `flags`：32 位无符号整数，原样保存并回传（`0 .. 4294967295`）。
- `exptime`：`0` 永不过期；`1 .. 2592000`（30 天）为相对当前时间的秒数；
  `> 2592000` 为绝对 unix 时间（秒）；负数按已过期处理。
- `bytes`：数据块字节数；默认上限 1 MiB（`max_value_bytes` 可配），
  超限时吞掉数据块并返回 `SERVER_ERROR object too large for cache`。
- 行过长：非 `get`/`gets` 命令行超过 1024 字节仍无换行时直接断开连接；
  `get`/`gets` 多 key 行上限 16 KiB（防止内存被打满）。

### 3.3 错误回复

| 回复 | 触发场景 |
|---|---|
| `ERROR` | 未知命令、空行、参数个数不对、不支持的 `stats` 子命令 |
| `CLIENT_ERROR bad command line format` | key 非法、flags/exptime/bytes/cas 解析失败、存储命令参数个数不对 |
| `CLIENT_ERROR bad data chunk` | 数据块结尾不是 `\r\n` |
| `CLIENT_ERROR invalid exptime argument` | `touch`/`flush_all` 的 exptime 非法 |
| `CLIENT_ERROR invalid numeric delta argument` | `incr`/`decr` 的 delta 不是 64 位无符号十进制数 |
| `CLIENT_ERROR cannot increment or decrement non-numeric value` | 目标 value 不是 64 位无符号十进制数 |
| `CLIENT_ERROR bad command line format.  Usage: delete <key> [noreply]` | `delete` 带 1.6 已移除的延迟参数（非 0） |
| `SERVER_ERROR object too large for cache` | value（含 append/prepend 合并后）超过 `max_value_bytes` |

### 3.4 已验证的客户端

| 客户端 | 状态 |
|---|---|
| `pymemcache` 4.0.0（`Client`，`default_noreply=False/True`） | e2e 全量用例 |
| 裸 socket（手写文本报文） | 进程内 49 个用例 + 双目标对比 20 个用例 |

---

## 4. 命令支持

共 **16 条**命令（另有 `noreply` 变体）：

### 4.1 存储（6）

| 命令 | 说明 |
|---|---|
| `set key flags exptime bytes [noreply]` | 无条件写入/覆盖，换新 CAS |
| `add key flags exptime bytes [noreply]` | 仅 key 不存在（或已过期）时写入，否则 `NOT_STORED` |
| `replace key flags exptime bytes [noreply]` | 仅 key 存在时写入，否则 `NOT_STORED` |
| `append key flags exptime bytes [noreply]` | 追加到现有 value 末尾；保留原 flags/exptime；key 不存在返回 `NOT_STORED` |
| `prepend key flags exptime bytes [noreply]` | 拼到现有 value 开头；保留原 flags/exptime；key 不存在返回 `NOT_STORED` |
| `cas key flags exptime bytes cas_unique [noreply]` | CAS 匹配则写入（`STORED`）；不匹配 `EXISTS`；key 不存在 `NOT_FOUND` |

- 成功返回 `STORED`；合并后 value 超过上限返回 `SERVER_ERROR object too large for cache`，原值保持不变。
- `cas` 成功/冲突/缺失分别计入 `cas_hits` / `cas_badval` / `cas_misses`。

### 4.2 读取（2）

| 命令 | 说明 |
|---|---|
| `get key [key...]` | 返回 `VALUE <key> <flags> <bytes>\r\n<data>\r\n`，末尾 `END`；缺失 key 跳过 |
| `gets key [key...]` | 同 `get`，每行额外带 `<cas unique>` |

- 多 key 按请求顺序返回；重复 key 也会按次返回。

### 4.3 删除 / 计数 / 过期（5）

| 命令 | 说明 |
|---|---|
| `delete key [noreply]` | `DELETED` / `NOT_FOUND`；1.6 已移除延迟参数（非 0 返回用法错误；兼容旧式 `delete key 0`） |
| `incr key value [noreply]` | 64 位无符号递增（溢出按 2^64 回绕），返回新值十进制字符串；key 缺失 `NOT_FOUND`；非数字报错 |
| `decr key value [noreply]` | 64 位无符号递减（下溢钳到 0）；错误语义同 `incr` |
| `touch key exptime [noreply]` | 仅修改过期时间（不改变 CAS）：`TOUCHED` / `NOT_FOUND` |
| `flush_all [delay] [noreply]` | 立即清空全部 item；带 `delay` 秒时到点让旧 item 失效（之后新写入的保留），回复 `OK` |

- `incr`/`decr` 保持 flags 与 exptime，更新 CAS；支持任意 64 位无符号 decimal（前导零会规范化为十进制）。

### 4.4 服务与统计（3）

| 命令 | 说明 |
|---|---|
| `version` | 返回 `VERSION 1.6.0-sqlite` |
| `stats` / `stats reset` | `stats` 返回基本计数（真实键名）；`stats reset` 清空内存计数并回复 `RESET` |
| `quit` | 关闭连接，不回复 |

`stats` 输出的键包括：`pid`、`uptime`、`time`、`version`、`pointer_size`、`rusage_user`、
`rusage_system`、`max_connections`、`curr_connections`、`total_connections`、
`rejected_connections`、`connection_structures`、`cmd_get`、`cmd_set`、`cmd_flush`、
`cmd_touch`、`get_hits`、`get_misses`、`get_expired`、`get_flushed`、`delete_hits`、
`delete_misses`、`incr_hits`、`incr_misses`、`decr_hits`、`decr_misses`、`cas_hits`、
`cas_misses`、`cas_badval`、`touch_hits`、`touch_misses`、`store_too_large`、
`bytes_read`、`bytes_written`、`curr_items`、`total_items`、`bytes`、`limit_maxbytes`、
`threads`、`accepting_conns`、`auth_cmds`、`auth_errors`。

- `limit_maxbytes` 固定为 `0`（磁盘落盘，没有内存上限）；`rusage_*` / `threads` 为进程近似值。

---

## 5. 未支持与降级

| 能力 | 现状 | 建议 |
|---|---|---|
| 二进制协议（magic `0x80`） | **不支持**：首字节 `0x80` 直接断开连接 | 使用文本协议客户端（pymemcache 默认文本协议） |
| UDP 协议 | 不支持 | 只用 TCP |
| `stats items` / `stats slabs` / `stats sizes` / `stats conns` | 不做细节，返回 `ERROR`（不假装返回空数据） | 用普通 `stats` 的基础计数；容量看 `curr_items`/`bytes` |
| `stats cachedump` / `lru_crawler` | 不支持 | 控制台只读 KV 列表可看 key 概览 |
| 元命令 `mg`/`ms`/`md`/`ma`/`mn`/`me`（1.6 meta protocol） | 不支持，返回 `ERROR` | 用经典文本命令 |
| SASL 认证 | 不支持 | 用 `server.bind=127.0.0.1` 限制来源 |
| TLS | 不支持 | 内网/本地使用 |
| 集群、主从复制、一致性哈希 | 不支持 | 单机使用；客户端分片可自行接多个实例（不同端口/数据目录） |
| 内存上限 / LRU 淘汰 / slab 分配 | 无 | 数据落盘，按 SQLite 文件容量；不模拟内存淘汰 |
| `-I` 启动参数 | 不提供 | 用配置项 `max_value_bytes`（默认 1 MiB） |
| `delete key time` 延迟删除 | 非 0 时间参数按 1.6 语义报用法错误（兼容 `delete key 0`） | 客户端不再依赖延迟删除 |
| keyspace notifications / watch / 日志 | 无 | 应用层自行处理 |
| `flush_all` 的精确全局时间线 | 近似：到点删除 `created_at <= flush_at` 的 item | 需要精确刷新语义时避免依赖延迟参数 |

未实现的命令统一返回 `ERROR\r\n`（未知命令不猜测、不静默成功）。

---

## 6. 技术架构

### 6.1 分层

```
             pymemcache / 任意 Memcached 文本协议客户端
                              │ TCP :11211
┌─────────────────────────────▼─────────────────────────────┐
│ server/memcached/protocol.py  行读取、分词、参数解析、错误文案 │
├───────────────────────────────────────────────────────────┤
│ server/daemon.py              accept 循环、每连接一线程      │
├───────────────────────────────────────────────────────────┤
│ server/memcached/core.py      会话循环、命令分发、统计计数     │
│   ├─ MemcachedHandler         每个连接一个实例              │
│   └─ MemcachedMiddleware      共享引擎 + 内存计数器          │
├───────────────────────────────────────────────────────────┤
│ server/memcached/engine.py    SQLite 引擎（item/CAS/过期）   │
└─────────────────────────────┬─────────────────────────────┘
                              ▼
                     data/memcached.db（WAL）
```

### 6.2 一次请求的生命周期

1. `MemcachedHandler.serve_loop` 用 `LineReader` 从 socket 读一行（带缓冲，支持流水线）。
2. `tokenize` 分词，按命令名分发到 `_handle_storage` / `_handle_get` / …。
3. 存储命令继续读 `<bytes>` 数据块 + `\r\n`；超限对象吞掉数据块后回 `SERVER_ERROR`。
4. 命令处理只调用 `MemcachedEngine`，返回原始文本回复（`STORED` / `VALUE ...` / 错误串）。
5. `MemcachedHandler.send` 加锁 `sendall`，同时累计 `bytes_written`。
6. 异常兜底：连接关闭（EOF/超长行/二进制魔数）直接收尾；其它异常记日志并回
   `SERVER_ERROR internal error`。

### 6.3 线程与并发

- 一连接一线程，无连接池上限，无背压（与其它中间件一致）。
- 每个线程一条 SQLite 连接（thread-local）；**写**用进程内 `RLock` + `BEGIN IMMEDIATE`
  串行化，异常回滚；**读**走 WAL 快照，不被写阻塞。
- 无跨进程共享状态；每个项目一套独立端口 + 数据目录。
- 计数器（`cmd_get` 等）在进程内加锁累加，重启清零。

### 6.4 存储模型

```sql
items(
    key BLOB PRIMARY KEY,     -- 二进制安全的 key，≤250 字节
    value BLOB NOT NULL,      -- 原始字节，≤ max_value_bytes
    flags INTEGER NOT NULL,   -- 32 位无符号整数
    expire_at INTEGER,        -- unix 毫秒时间戳；NULL = 永不过期
    cas INTEGER NOT NULL,     -- 全局递增唯一值
    created_at INTEGER NOT NULL -- unix 毫秒；延迟 flush_all 用
) WITHOUT ROWID;

meta(
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_cas INTEGER NOT NULL, -- CAS 发号器
    flush_at INTEGER           -- 延迟 flush_all 的截止时间（NULL = 无）
);
```

- key / value 都以 BLOB 存储，二进制安全；flags 原样回传。
- `WITHOUT ROWID` 少一层间接；key 即聚簇主键。
- 过期判断：`expire_at IS NOT NULL AND expire_at <= now` 视为不存在，读到时顺带删除。
- `flush_all delay`：记录 `flush_at = now + delay*1000`；到点后删除
  `created_at <= flush_at` 的旧 item，之后新写入（`created_at > flush_at`）保留。

### 6.5 原子性与 CAS

| 场景 | 实现 |
|---|---|
| 单条命令 | 写操作在 `BEGIN IMMEDIATE ... COMMIT` 内完成；读-改-写（add/replace/append/prepend/cas/incr/decr）整体原子 |
| CAS | 事务内读取现有 `cas` 与请求 token 比较；不匹配返回 `EXISTS` 不修改；匹配后发新号写入 |
| 唯一值递增 | `meta.next_cas` 持久化自增；重启后接着上一个值继续递增 |
| 过期惰性删除 | 读时判断；删除语句带 `key + cas + expire_at` 条件，避免误删并发新写入 |
| `flush_all` | 立即清空 `items`；延迟清空写 `meta.flush_at`，到点首次访问/查询时补删 |

### 6.6 过期与 flush

- 惰性过期：任何 `get/gets/delete/incr/decr/touch/store` 都先检查 `expire_at`，过期即删
  （`stats` 与列表查询在 SQL 层过滤过期项，不主动删除物理行）。
- 无后台清理线程；长期不访问的过期行会留在文件里，直到下次访问或 `flush_all`。
- `exptime` 换算：`0` → 永不过期；负数 → 立即过期；`≤2592000` → 相对秒；
  `>2592000` → 绝对 unix 秒。`touch` 用同一套规则。

### 6.7 协议实现要点

- `LineReader` 缓冲 socket 字节；命令行查找 `\n` 并去掉行尾 `\r`（兼容裸 LF）。
- 无换行且缓冲超过 1024 字节时：`get`/`gets` 允许到 16 KiB，其余命令直接断开连接
  （与真实 memcached 的 `conn_closing` 行为一致）。
- 存储命令的数据块按 `<bytes>` 精确读取，再校验结尾 `\r\n`；超限时读完 `bytes + 2`
  字节丢弃，保持连接同步。
- `noreply` 命令：响应全部抑制；后续命令仍在同一连接上按序处理。
- 二进制协议首字节 `0x80` 立即断开（不做半吊子解析）。

---

## 7. 运维

### 7.1 文件

| 文件 | 说明 |
|---|---|
| `data/memcached.db` | 主数据文件（SQLite） |
| `data/memcached.db-wal` | WAL 日志（写入中） |
| `data/memcached.db-shm` | 共享内存索引 |

`PRAGMA journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout=5000`。

### 7.2 备份

- **停服拷贝**：`Ctrl+C` 后复制 `memcached.db`（WAL 已合并）最稳妥。
- **在线备份**：SQLite `VACUUM INTO 'backup.db'` 或 `.backup`；直接复制运行中的 `.db`
  需连同 `-wal`/`-shm` 一起，且有一致性风险。
- 没有 RDB/AOF 之类的内存快照；数据每次写事务提交即落盘。

### 7.3 崩溃恢复

`synchronous=NORMAL` 下进程崩溃不丢已提交事务；**断电**可能丢最近若干事务。
WAL 由 SQLite 自动回放恢复。

### 7.4 多实例

同一台机器可跑多个实例，只要 `data` 目录不同、端口不同；每个实例一组 `.db` 文件，
互不影响。多个项目在同一个 `serve` 进程里也通过项目级端口/数据目录隔离。

### 7.5 Windows 注意

Windows 下端口使用 `SO_EXCLUSIVEADDRUSE` 独占绑定，端口被占用时启动失败，
不会出现"连到旧进程"的诡异现象。测试里用 `port=0` 由系统分配。

### 7.6 日志与停止

- 启动/停止日志输出到 stderr 并追加写入 `logs/serve.log`（`--no-log` / `SQLITEANY_LOG_DIR` 见 config.md）。
- `Ctrl+C` 关闭监听 socket、断开所有客户端，最多等 3 秒让进行中的命令收尾，再关 SQLite 连接。
- `python main.py serve` 默认只起控制台；memcached 需在设置页手动启动或在配置里
  设 `enabled: true` 随 serve 自启动。

---

## 8. 测试与覆盖

### 8.1 运行

```bash
python -m unittest discover -s tests/memcached -t .    # 进程内 49 个（原始 socket）
python -m unittest tests.e2e.test_memcached -v         # e2e 7 个（pymemcache 4.0.0）
SQLITEANY_E2E_TARGET=sim python -m unittest tests.realenv.test_memcached -v  # 对比 20 个
```

e2e 依赖：临时 venv 里 `pip install pymemcache==4.0.0`。真实侧需要本机有
Memcached 1.6 端点（默认 `127.0.0.1:11212`，可用 `SQLITEANY_REAL_MEMCACHED_PORT` 覆盖）；
不可达时整组跳过。

### 8.2 用例分布（进程内 49 个）

| 文件 | 用例数 | 重点 |
|---|---|---|
| `tests/memcached/test_protocol.py` | 9 | set/get、flags、二进制值、version/quit、未知命令、流水线/LF、key 校验、坏报文、超长行断开、二进制魔数 |
| `tests/memcached/test_storage.py` | 7 | add/replace、append/prepend、保留 flags/exptime、超限、noreply、默认 1 MiB 上限、重启持久化 + WAL |
| `tests/memcached/test_expiry.py` | 8 | 相对过期、30 天分界、负数 exptime、过期对 add/replace/incr 的语义、touch、惰性过期计数、flush_all 立即/延迟、append 保留过期 |
| `tests/memcached/test_cas.py` | 6 | gets 返回 CAS、CAS 成功/冲突/缺失、noreply、变更更新 CAS、唯一值递增、touch 不改 CAS、语法错误 |
| `tests/memcached/test_arithmetic.py` | 6 | incr/decr、缺失/非数字、非法 delta、64 位回绕/下溢、计数与 noreply、CAS/过期保持 |
| `tests/memcached/test_multi.py` | 8 | 多 key 顺序/重复、gets 多 key、参数个数错误、stats 真实键名与计数、curr_items/bytes、stats reset 与不支持子命令、delete 用法、flush_all 清理 |
| `tests/memcached/test_console.py` | 5 | 只读概览/KV 列表、前缀过滤/二进制/预览截断、过期过滤、只读约束（405）、静态页面与 HTTP API |

### 8.3 覆盖率（`coverage` 7.15.2，行覆盖）

```bash
python -m coverage run --include="server/memcached/*,server/console/memcached.py" \
  -m unittest discover -s tests/memcached -t .
python -m coverage report -m
```

| 模块 | 覆盖率 | 未覆盖说明 |
|---|---|---|
| `server/memcached/protocol.py` | 96% | 极端整数边界分支 |
| `server/memcached/engine.py` | 94% | 个别并发/异常回滚分支 |
| `server/memcached/core.py` | 90% | 二进制/超长行边界与异常兜底分支 |
| `server/console/memcached.py` | 88% | supervisor 配置读取与异常分支 |
| 合计（745 语句） | 92% | — |

### 8.4 已验证的行为

- 原始 socket 报文覆盖命令、过期、CAS、incr/decr 边界、多 key、错误路径、`noreply`；
- 8 项存储命令的返回码与错误文案逐字节断言；
- 重启后 key/value/flags/CAS 持久化，`memcached.db` 确为 WAL 模式；
- `pymemcache` 4.0.0 在真子进程上完成 set/get/get_many/incr/decr/touch/CAS/version/stats/flush_all/重启持久化；
- 双目标（sim + memcached 1.6）对比用例 20 个，sim 侧全绿。

### 8.5 未覆盖

- 长稳/长时间运行（WAL 增长、连续过期）；
- 压测（吞吐、P99 延迟、写争用）；
- 故障注入（断电、磁盘满、连接半开）；
- 真实 memcached 二进制协议客户端、其他语言客户端；
- 极大 key/恶意报文 fuzz。

---

## 9. 性能与容量

- **写路径**：每条写命令一次 `BEGIN IMMEDIATE` + 提交，WAL 追加写；写操作全局串行。
- **读路径**：WAL 快照，不阻塞写；小型 item 读取不复制整库，仅按 key 查聚簇主键。
- **规模建议**：单机、百万级 key 以内、百/千级 QPS 场景先做压测；数据落盘，冷数据延迟高于内存缓存。
- **大对象成本**：`get_many` 大 value 会完整读入内存再发送；`stats` 会统计非过期 item 数与 value 总字节。
- **本机量级实测**（2026-12-16，进程内 loopback，单连接顺序 1000 次，value 100 字节，
  `tests/memcached/helper.py` 原始 socket）：`set` 约 **7556 ops/s**（1000 次 0.132s），
  `get` 约 **13778 ops/s**（1000 次 0.073s）。只作量级参考；真实磁盘/并发场景会下降。

---

## 10. 与真实 Memcached 的差异清单

| 维度 | 真实 Memcached 1.6 | 本实现 |
|---|---|---|
| 存储介质 | 内存 + slab，LRU 淘汰 | 磁盘 SQLite + WAL，无淘汰 |
| 进程重启 | 数据丢失（除非外部持久化） | 数据保留在 `memcached.db` |
| 协议 | 文本 + 二进制 + UDP | 仅文本协议；0x80 二进制直接断开；无 UDP |
| 认证 | 可编译 SASL | 无 SASL |
| `stats` | 大量 items/slabs/conns 细节 | 基础计数（真实键名），`items/slabs/sizes/conns` 返回 `ERROR` |
| 过期清理 | 惰性 + LRU crawler 采样 | 仅惰性（访问时检查） |
| `flush_all` 延迟 | 基于内部相对时钟 | 基于 `created_at <= flush_at`，近似语义 |
| 内存上限/`-I` | `-m`/`-I` 控制内存与 item 上限 | 无内存上限；`max_value_bytes` 配置项控制单条 value 上限（默认 1 MiB） |
| CAS 唯一值 | 进程内计数（重启重置） | 持久化 `meta.next_cas`，重启后继续递增 |
| 键校验 | 1.6 拒绝超长/控制字符 key | 同：≤250 字节，无空格/控制字符 |
| `delete key time` | 1.6 已移除，返回用法错误 | 同 |
| `incr`/`decr` 64 位 | 无符号 64 位，递增回绕、递减钳 0 | 同 |
| `append`/`prepend` | 保留 flags 与 exptime | 同 |
| `touch` | 只改过期时间，不改 CAS | 同 |
| 版本字符串 | `VERSION 1.6.x` | `VERSION 1.6.0-sqlite` |

---

## 11. 扩展指南

### 11.1 新增一条 Memcached 命令

1. 若需要新的持久化行为，在 `server/memcached/engine.py` 增加方法（写操作放进
   `with self._write():` / `_fetch()`，注意惰性过期和 `_flush_due`）。
2. 在 `server/memcached/core.py` 的 `handle_line` 分发里加分支与 `_handle_xxx`：
   参数解析用 `protocol.py` 的 `parse_uint` / `parse_int32` / `valid_key`，
   回复直接 `self.send(b"...\r\n")`，`noreply` 用 `_split_noreply` + `_reply`。
3. 更新 `docs/memcached.md` 第 4 节命令表与第 5 节（如新增缺口）。
4. 在 `tests/memcached/` 补正向 + 错误用例，跑
   `python -m unittest discover -s tests/memcached -t .`。

### 11.2 新增一个中间件

1. 新建 `server/<name>/`，实现 `Middleware.create_handler` 返回处理器
   （非 RESP 协议在处理器上实现 `serve_loop`，可参考 `server/memcached/core.py`
   或 `server/mqtt/core.py`）。
2. 在 `server/__init__.py` 的 `REGISTRY` 登记。
3. 在 `server/config.py` 的 `PROJECT_SERVICES` / `SECTIONS` / `DEFAULT_PORTS` /
   `SERVICE_DEFAULTS` 登记；在 `server/supervisor.py` 的 `DATA_FILES` / `SERVICE_SPECS` 登记。
4. 在控制台 `server/console/api.py` 加路由，按需写 `server/console/<name>.py` 与 `ui/<name>/index.js`，
   并在 `ui/assets/app.js` 的 `NAV` 加页面入口。
5. 按本文结构写 `docs/<name>.md`，更新 `docs/completeness.md/json`、README、`tests/e2e/` 与 `tests/realenv/`。

---

## 12. FAQ / 排错

**Q：端口启动失败？**
A：Windows 下端口独占绑定。检查 `netstat -ano | findstr :11211` 是否有残留进程；
测试用 `port=0` 由系统分配。

**Q：`npm` 工具/客户端报 `CLIENT_ERROR bad command line format`？**
A：key 超过 250 字节、含空格/控制字符，或 flags/exptime/bytes 不是合法十进制整数。
对照第 3 节检查报文。

**Q：写入大 value 返回 `SERVER_ERROR object too large for cache`？**
A：默认单条 value 上限 1 MiB；在 `config.jsonc` 里调大
`projects[].services.memcached.max_value_bytes`（注意同时受 SQLite/内存约束）。

**Q：`append`/`prepend` 为什么没生效？**
A：key 必须已存在（否则 `NOT_STORED`）；合并后的长度不能超过 `max_value_bytes`。
它们会保留原 flags 与 exptime，命令里的 flags/exptime 被忽略。

**Q：`incr`/`decr` 报非数字？**
A：现存 value 必须是 64 位无符号十进制文本（例：`0005` 可，`-1`/`abc`/超过 2^64-1 不可）。
`incr` 溢出按 2^64 回绕；`decr` 下溢钳到 0。

**Q：`stats items` 为什么返回 `ERROR`？**
A：本实现明确不做 `stats items/slabs/sizes` 细节（见第 5 节），不会假装返回空数据。

**Q：过期 key 为什么还在文件里？**
A：过期是惰性检查，读/写访问到才会物理删除；`stats` 与列表查询会过滤过期项。
可 `flush_all` 或停服 `VACUUM` 收缩文件。

**Q：重启后数据还在吗？**
A：在。数据写入 `data/memcached.db`（WAL），重启后 key/value/flags/CAS 都保留。
需要空库时删除 `.db` 及 `-wal`/`-shm` 或执行 `flush_all`。
