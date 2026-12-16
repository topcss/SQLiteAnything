# LDAP 兼容中间件（SQLiteAnything / ldap）

> **配置/入口已更新**：`serve` 只读 `config.jsonc`（多项目），不再支持 `--redis` 等端口参数。
> 本文命令里的端口/鉴权开关请改为 `projects[].services.ldap.port` / `enabled` / 对应选项，
> 或直接在 Web 设置页修改；字段说明与迁移见 [config.md](config.md)。

用**一个 Python 进程 + 一个 SQLite 文件**提供 LDAP v3 目录服务子集：
`ldap3` 等目录客户端改一个端口就能连，不需要安装 OpenLDAP / 389ds。
服务端只用 Python 标准库，ASN.1 BER 编解码是自己写的小子集，零第三方依赖。

```
python main.py serve
# [ldap] 已监听 127.0.0.1:389，数据 data/ldap.db
```

---

## 1. 概览

| 项目 | 值 |
| --- | --- |
| 协议 | LDAP v3 子集（RFC 4511）：TCP + BER（定长编码，短/长格式长度） |
| 默认端口 | `389`（可在配置/设置页改） |
| 数据文件 | `<data_dir>/ldap.db`（WAL 模式，另有 `-wal` / `-shm` 临时文件） |
| 传输 | 纯 TCP；不做 TLS/StartTLS |
| 认证 | simple bind（version 3）：匿名、配置的 admin DN + 密码；SASL 明确回 7 |
| 写权限 | 配置了 `admin_password` 时写操作需先 admin bind（否则 50）；未配置时开放模式，匿名可读写 |
| 字符编码 | 属性值/DN 按 UTF-8 文本处理（非法字节用 U+FFFD 替换） |
| 单条报文上限 | 8 MiB（超过按协议错误断开） |

已经实现的行为：

- LDAPMessage 外层 SEQUENCE 分帧：TCP 分包/粘包、长度 >127 的长格式；
- 操作：Bind / Search / Add / Del / Modify / ModifyDN / Compare / Abandon / Unbind / Extended；
- Bind：匿名、admin DN + 密码、密码错 49、空 DN + 非空密码 49、SASL 7、version≠3 回 2；
- Search：Root DSE、base/one/sub 三种 scope、`and`/`or`/`not`/`equalityMatch`/`present`/
  `substrings`（初/中/尾）/`greaterOrEqual`/`lessOrEqual`、属性选择（`*`/`1.1`/列表）、
  `sizeLimit`、`typesOnly`；
- 写操作：Add（`objectClass` 必填）、Del（非叶子 66）、Modify（add/delete/replace）、
  ModifyDN（newrdn + deleteoldrdn + newSuperior，子树 DN 一并更新）、Compare（5/6）；
- DN 解析与规范化：大小写不敏感、转义（`\,` `\+` `\=` `\\` `\XX` 等）、多值 RDN、父 DN 推导；
- 多值属性；属性名/值比较大小写不敏感（caseIgnore 语义）；
- 控制台只读条目浏览：`/api/ldap/overview`、`/api/ldap/entries` 与 `ui/ldap` 页面；
- 143 个进程内用例（手写 BER，不依赖 ldap3）+ 8 个 ldap3 e2e + 17 条 realenv 双目标用例（sim 已实测）。

代码位置（行数由 `wc -l` 统计，2026-12-16）：

| 文件 | 行数 | 职责 |
| --- | ---: | --- |
| `server/ldap/__init__.py` | 14 | 包导出：`LdapMiddleware`、`find_live_ldap` |
| `server/ldap/errors.py` | 73 | 结果码常量、文案、`LdapError` |
| `server/ldap/ber.py` | 193 | 最小 BER 编解码（tag/长度/INTEGER/OCTET/SEQUENCE/SET/Reader） |
| `server/ldap/dn.py` | 194 | DN 解析、转义、规范化、父 DN 推导 |
| `server/ldap/protocol.py` | 304 | 过滤器解析/匹配、属性选择、LDAPMessage 编码 |
| `server/ldap/engine.py` | 263 | SQLite `entries` 单表、WAL、事务、子树查询/重命名 |
| `server/ldap/core.py` | 901 | `LdapMiddleware` / `LdapHandler`：分帧、操作分发、鉴权 |
| `server/console/ldap.py` | 117 | `/api/ldap/*` 只读浏览 API |
| `ui/ldap/index.js` | 115 | 控制台只读条目页 |

---

## 2. 快速开始

### 2.1 启动

在 `config.jsonc` 里给项目加 `ldap` 节（或在 Web 设置页「服务与端口」启动）：

```jsonc
{
  "projects": [{
    "id": "default",
    "data": "data",
    "services": {
      "ldap": {
        "enabled": true,
        "port": 389,
        "admin_dn": "cn=admin,dc=example,dc=com",
        "admin_password": "s3cret",
        "naming_contexts": "dc=example,dc=com"
      }
    }
  }]
}
```

```powershell
python main.py serve
# [ldap] 已监听 127.0.0.1:389，数据 data/ldap.db
```

选项说明见 [config.md](config.md) 第 4 节：

- `admin_dn`：管理员 DN（默认 `cn=admin,dc=example,dc=com`）；
- `admin_password`：留空/不写 = 开放模式，匿名可读写；配置后写操作必须先以 admin bind；
- `naming_contexts`：Root DSE 的 `namingContexts` 值（多个用 `|` 分隔）；不强制目录条目必须在此前缀下。

### 2.2 ldap3 示例

先装客户端库（只装在客户端侧，服务端不需要）：

```powershell
pip install ldap3==2.9.1
```

```python
import ldap3

# 服务端没有 schema 发布，get_info 用 NONE，避免客户端去读 subschemaSubentry
server = ldap3.Server("127.0.0.1", port=389, get_info=ldap3.NONE)
conn = ldap3.Connection(
    server, user="cn=admin,dc=example,dc=com", password="s3cret",
    authentication=ldap3.SIMPLE, auto_bind=True)

conn.add("dc=example,dc=com", ["top", "domain"], {"dc": "example"})
conn.add("ou=people,dc=example,dc=com", ["top", "organizationalUnit"],
         {"ou": "people"})
conn.add("cn=alice,ou=people,dc=example,dc=com",
         ["top", "person", "inetOrgPerson"],
         {"cn": "alice", "sn": "Smith", "uid": "alice",
          "mail": ["alice@example.com"]})

conn.search("ou=people,dc=example,dc=com", "(&(objectClass=person)(sn=Smith))",
            search_scope=ldap3.SUBTREE, attributes=["cn", "uid", "mail"])
print(conn.response[0]["dn"], conn.response[0]["attributes"])

conn.modify("cn=alice,ou=people,dc=example,dc=com", {
    "mail": [(ldap3.MODIFY_ADD, ["alice2@example.com"])],
    "sn": [(ldap3.MODIFY_REPLACE, ["Jones"])],
})
print(conn.compare("cn=alice,ou=people,dc=example,dc=com", "sn", "Jones"))

conn.delete("cn=alice,ou=people,dc=example,dc=com")
conn.unbind()
```

匿名只读连接：

```python
anon = ldap3.Connection(ldap3.Server("127.0.0.1", port=389, get_info=ldap3.NONE),
                        authentication=ldap3.ANONYMOUS, auto_bind=True)
anon.search("", "(objectClass=*)", search_scope=ldap3.BASE,
            attributes=["namingContexts", "supportedLDAPVersion", "vendorName"])
print(anon.response[0]["attributes"])
anon.unbind()
```

### 2.3 不装客户端也能验证（裸报文）

匿名 simple bind 的完整字节（`messageID=1`）：

```
30 0c 02 01 01 60 07 02 01 03 04 00 80 00
```

- `30 0c`：LDAPMessage SEQUENCE，长 12；
- `02 01 01`：messageID 1；
- `60 07`：BindRequest [APPLICATION 0]，长 7；
- `02 01 03`：version 3；`04 00`：空 DN；`80 00`：simple 认证空密码。

服务端回 BindResponse `30 0c 02 01 01 61 07 0a 01 00 04 00 04 00`（resultCode 0 success）。

### 2.4 Web 控制台

服务运行时打开 `http://127.0.0.1:8080/#/ldap`（或「服务治理 → LDAP」）：

- 统计卡片：条目数、在线连接、请求累计、数据文件大小；
- 只读条目表：DN、属性 JSON、更新时间，支持按 DN 文本过滤；
- 接口：`GET /api/ldap/overview`、`GET /api/ldap/entries?base=&limit=200`；
- 写入只走 389 端口 LDAP 协议，控制台不提供写接口。

---

## 3. 协议

### 3.1 LDAPMessage 与 BER 分帧

```
LDAPMessage ::= SEQUENCE {
    messageID    INTEGER (0 .. maxInt),
    protocolOp   CHOICE { ... },
    controls     [0] Controls OPTIONAL
}
```

- 连接层按 `0x30` + 长度字段读满一整帧再解析：支持短格式（0–127）与长格式
  （`0x81/0x82/0x83/0x84`，>127 字节）；拒绝不定长（`0x80`）与多字节 tag；
- TCP 分包（1 字节/3 字节切片）与粘包（一次 `sendall` 两条消息）都由连接层缓冲处理；
- 外层不是 SEQUENCE、长度超 8 MiB、内容截断 → 记 WARN 并关闭连接；
- 响应按请求的 messageID 原样回显；消息都是「一问一答」式（Search 先多条 Entry 再 Done）。

### 3.2 操作与标签

| 操作 | 请求 tag | 响应 tag | 说明 |
| --- | ---: | ---: | --- |
| BindRequest | `0x60` | `0x61` BindResponse | simple（`0x80`）/ SASL（`0xA3`） |
| UnbindRequest | `0x42` | — | 无响应，关闭连接 |
| SearchRequest | `0x63` | `0x64` Entry + `0x65` Done | 0..N 条 SearchResultEntry，最后 SearchResultDone |
| ModifyRequest | `0x66` | `0x67` ModifyResponse | add(0) / delete(1) / replace(2) |
| AddRequest | `0x68` | `0x69` AddResponse | 条目 + AttributeList |
| DelRequest | `0x4A` | `0x6B` DelResponse | 请求体是裸 DN（隐式 primitive） |
| ModifyDNRequest | `0x6C` | `0x6D` ModifyDNResponse | newrdn + deleteoldrdn + 可选 newSuperior[0] |
| CompareRequest | `0x6E` | `0x6F` CompareResponse | 结果码 6 compareTrue / 5 compareFalse |
| AbandonRequest | `0x50` | — | 无响应，尽力而为（忽略） |
| ExtendedRequest | `0x77` | `0x78` ExtendedResponse | 统一回 53 unwillingToPerform |

每个操作的结果体（LDAPResult）都是：

```
resultCode ENUMERATED, matchedDN LDAPDN, diagnosticMessage LDAPString
```

### 3.3 结果码

| 码 | 名称 | 本实现何时返回 |
| ---: | --- | --- |
| 0 | success | 成功 |
| 1 | operationsError | ModifyDN 把条目移进自己的子树 |
| 2 | protocolError | BER 字段非法 / Bind version≠3 / 未知 scope / 非法 modify 操作等 |
| 4 | sizeLimitExceeded | Search 命中数超过 `sizeLimit`（已返回前 N 条） |
| 5 | compareFalse | Compare 不匹配（含属性不存在） |
| 6 | compareTrue | Compare 匹配 |
| 7 | authMethodNotSupported | Bind 用 SASL 或未知认证 choice |
| 16 | noSuchAttribute | Modify delete 不存在的属性或属性值 |
| 32 | noSuchObject | 搜索/删除/修改/比较的条目不存在；Add 的父条目不存在 |
| 34 | invalidDNSyntax | DN/newrdn/newSuperior/baseObject/Bind name 语法错 |
| 49 | invalidCredentials | 密码错、非 admin DN、空 DN 带密码、开放模式下绑非空 DN |
| 50 | insufficientAccessRights | 配置了 admin_password 且未 admin bind 就执行写操作 |
| 53 | unwillingToPerform | ExtendedRequest（StartTLS/WhoAmI 等）、approxMatch/extensibleMatch 过滤器 |
| 64 | namingViolation | Add/ModifyDN 使用空 DN（Root DSE 不可写） |
| 65 | objectClassViolation | Add 缺 `objectClass` 或为空；Modify/ModifyDN 删光 `objectClass` |
| 66 | notAllowedOnNonLeaf | 删除仍有子条目的条目 |
| 68 | entryAlreadyExists | Add 的 DN 已存在；ModifyDN 目标 DN 已存在 |
| 80 | other | 未知 protocolOp、服务端内部未预期异常 |

### 3.4 Bind 规则

- simple bind（`authentication = simple [0]`）：
  - `name == ""` 且 `password == ""`：匿名 bind，成功，清空 admin 状态；
  - `name == ""` 且 `password != ""`：49（不允许「未认证 bind」）；
  - 非空 name：解析 DN（语法错 34）；规范 DN 与 `admin_dn` 相同且密码与
    `admin_password` 匹配（`hmac.compare_digest`）→ 成功并标记该连接为 admin；
    否则 49；
  - 未配置 `admin_password`（开放模式）：任何非空 DN 的 bind 都回 49（没有可校验账号），
    匿名读写不受限；
- SASL：回 7 authMethodNotSupported；
- version ≠ 3：回 2 protocolError（连接保留，可重新 bind）；
- 失败的 bind 会把连接重置为未认证状态；同一连接可以重新 bind。

### 3.5 DN 处理

- 大小写不敏感：属性类型小写、值 `casefold`；同一 RDN 内的多值组件排序后比较
  （`cn=Alice+uid=alice` 与 `UID=ALICE+cn=alice` 等价）；
- RDN 顺序敏感（`cn=a,ou=b` ≠ `ou=b,cn=a`）；
- 父 DN 由 RDN 推导：`parent("cn=alice,ou=people,dc=example,dc=com") = "ou=people,dc=example,dc=com"`，
  单 RDN 的父为空串 `""`；
- 转义：`\,` `\+` `\=` `\\` `\<` `\>` `\;` `\"` `\#` `\ ` 以及 `\XX` 十六进制字节
  （拼成 UTF-8）；非法转义/空 RDN/缺 `=`/非法属性类型/空属性名 → `DNError` → 34；
- 属性类型只接受 `descr`（`[A-Za-z][A-Za-z0-9-]*`）或数字 OID（如 `2.5.4.3`）；
- 显示用 DN 保留输入大小写（`format_dn` 做必要转义）；存储键 `dn_lower` 是规范键。

### 3.6 属性与 objectClass

- 条目用普通属性建模（`objectClass`、`cn`、`sn`、`mail` ...），**不做 schema 校验**；
- `objectClass` 必填且至少有一个值：Add 缺失/空值 → 65；Modify 删光或 ModifyDN 删光 → 65；
- 属性名大小写不敏感，值按 caseIgnore 语义比较（`cn=ALICE` 能命中 `Alice`）；
- 多值属性：Add 合并同名属性并去重（大小写不敏感），Modify add 去重、delete 按值删、
  replace 整体替换（空值集合 = 删除属性）；
- 属性值按 UTF-8 文本存取，非法字节解码时替换为 U+FFFD（不做二进制/BLOB 属性）；
- 不做属性继承、操作属性（`+`）、成员引用完整性校验。

### 3.7 Search 语义

- `scope`：`base(0)` 仅 base；`one(1)` 仅直接子条目（`parent_dn_lower = base`）；
  `sub(2)` base 本身 + 所有后代（DN 后缀 `,base`）；
- **Root DSE**：`base=""` + `scope=base` 返回虚拟条目（不落库），属性：
  `objectClass: top`、`namingContexts`（来自 `naming_contexts` 配置）、
  `supportedLDAPVersion: 3`、`supportedSASLMechanisms`（空）、`vendorName: SQLiteAnything`、
  `vendorVersion`；过滤条件同样作用于 Root DSE；
- `base=""` + `scope=one` 返回顶层条目（`parent_dn_lower=""`）；`scope=sub` 返回全部条目；
- 非空 base 不存在 → 32；base 语法错 → 34；
- `sizeLimit > 0`：按 `dn_lower` 顺序取前 N 条，若还有命中则 Done 返回 4 sizeLimitExceeded；
- `timeLimit`、`derefAliases` 解析但忽略；
- `typesOnly`：只返回属性名，值集合为空（ldap3 解析成 `None`/空）。

---

## 4. 接口清单

### 4.1 过滤器

| 过滤器 | tag | 支持 | 语义 |
| --- | ---: | --- | --- |
| `and` | `0xA0` | ✅ | 子过滤器全真；空 `and` 为真（匹配全部） |
| `or` | `0xA1` | ✅ | 任一为真；空 `or` 为假 |
| `not` | `0xA2` | ✅ | 取反（必须恰好一个子过滤器） |
| `equalityMatch` | `0xA3` | ✅ | 属性任一值 casefold 等于目标（空值允许） |
| `substrings` | `0xA4` | ✅ | initial `[0]` / any `[1]*` / final `[2]`，按出现顺序匹配（casefold） |
| `greaterOrEqual` | `0xA5` | ✅ | 任一值 casefold >= 目标 |
| `lessOrEqual` | `0xA6` | ✅ | 任一值 casefold <= 目标 |
| `present` | `0x87` | ✅ | 属性存在且至少有一个值 |
| `approxMatch` | `0xA8` | ❌ 53 | 不模拟模糊匹配，返回 unwillingToPerform |
| `extensibleMatch` | `0xA9` | ❌ 53 | 不支持匹配规则选择 |

### 4.2 属性选择

| `attributes` 请求 | 返回 |
| --- | --- |
| 空列表 / `*` / `+` | 条目全部属性（`+` 在本实现里与 `*` 同义，没有单独的运维属性） |
| `1.1`（且没有 `*`） | 不返回任何属性（只回 DN） |
| 指定列表 | 只返回命中的属性名（大小写不敏感；条目里不存在的属性直接省略） |

配合 `typesOnly` 时属性名照常返回、值集合为空。

### 4.3 控制台 API（只读）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/ldap/overview` | 运行状态、端口、条目数、数据文件大小、在线连接/请求累计、adminDn、namingContexts |
| GET | `/api/ldap/entries?base=&limit=200` | 条目列表（`base` 非空时只返回该子树；`limit` 1–1000）；属性按 `{属性名: [值...]}` 返回 |

服务未运行时（受 supervisor 管理时）这两个接口返回 `503 ServiceNotRunning`，
与其它中间件控制台一致。

---

## 5. 未支持与降级

| 功能 | 行为 |
| --- | --- |
| schema 校验 | 不做（可写入任意属性名/对象类，只要求 `objectClass` 非空） |
| SASL 认证 | BindRequest 带 SASL → 7 authMethodNotSupported，不继续握手 |
| StartTLS | ExtendedRequest `1.3.6.1.4.1.1466.20037` → 53 unwillingToPerform |
| WhoAmI / 其它 Extended | 统一回 53；不做任何扩展操作 |
| controls | 解析（校验结构）后忽略，包括 criticality=TRUE 的未知 control（不返回 12） |
| 分页/排序/VLV | 不支持（无 paged results / server-side sort 控件语义） |
| approxMatch / extensibleMatch | 过滤器解析阶段直接回 53 unwillingToPerform |
| TLS / LDAPS | 不监听 636，不做 TLS；纯 TCP |
| `timeLimit` / `derefAliases` | 字段解析但忽略，不生效 |
| `sizeLimit` | 支持：截断并返回 4 sizeLimitExceeded（不是静默成功） |
| AbandonRequest | 尽力而为：单连接顺序处理，没有在途请求可取消，忽略并保持连接 |
| 引用（referral） | 不支持（不返回 SearchResultReference） |
| 二进制属性 | 按 UTF-8 文本处理，非法字节替换为 U+FFFD |
| 属性值匹配规则 | 全部按 caseIgnore（casefold）比较，不区分大小写/整数/电话等语法 |
| 单条消息大小 | 8 MiB 上限，超过关闭连接 |
| 子树搜索 | 内存过滤全量命中集合；没有游标分页 |
| 复制/集群/多主 | 单进程、单文件 SQLite |

---

## 6. 技术架构

### 6.1 分层

```
TCP accept（server/daemon.py）
   └─ LdapHandler.serve_loop（core.py）        每连接一线程
        ├─ _FrameReader     按外层 SEQUENCE 长度读满一帧（分包/粘包）
        ├─ ber.py           最小 BER 编解码（Reader/encode_*）
        ├─ protocol.py      过滤器解析/匹配、属性选择、消息编码
        ├─ dn.py            DN 解析/规范化/父 DN 推导
        ├─ engine.py        SQLite entries 单表 + WAL + 写事务
        └─ LdapMiddleware   admin 配置、连接表、在线注册表
```

- `LdapMiddleware` 是 `Middleware` 子类，一个实例一个端口；
- `create_handler` 返回 `LdapHandler`，它实现 `serve_loop`，不走 RESP 读循环；
- `close()` 关闭所有连接、关引擎、从进程内 `_LIVE` 表注销（控制台按 `ldap.db`
  路径找运行中的实例以复用引擎）。

### 6.2 一次 Search 的生命周期

1. 连接线程读满 LDAPMessage 帧，解出 messageID / protocolOp / 可选 controls；
2. `_dispatch` 按 protocolOp tag 进入 `_search`；
3. 解 SearchRequest 字段，解析 base DN（语法错 34）与过滤器（不支持 53）；
4. Root DSE 特判：`base=""` + `scope=base` 直接用虚拟属性表匹配/选属性/回包；
5. 非空 base 查 `entries` 是否存在（不存在 32）；
6. `engine.search_scope` 取候选（base 主键查询 / one 走 `parent_dn_lower` 索引 /
   sub 用 `dn_lower=?` 或后缀 `substr` 过滤）；
7. 逐条 `match_filter`，按 `sizeLimit` 截断；
8. 每个命中条目发一条 SearchResultEntry（`0x64`），最后发 SearchResultDone（`0x65`）。

### 6.3 线程与并发

| 锁 | 保护什么 | 规则 |
| --- | --- | --- |
| `LdapMiddleware._lock`（RLock） | `_handlers` 在线连接集合、`online_count` | 只做集合操作，极短 |
| `Handler._lock` | 单连接的一次 `sendall` | 与其它中间件一致的发送锁 |
| `LdapEngine._write_lock` | 所有 SQLite 写 | 与 `BEGIN IMMEDIATE` 一起串行化，异常回滚 |

每个连接一个线程（与 MQTT / RESP 中间件一致）；读用线程局部 `sqlite3.Connection`，
WAL 允许控制台读不被写阻塞。

### 6.4 存储模型

```sql
CREATE TABLE entries (
    dn              TEXT NOT NULL,          -- 显示用 DN（保留输入大小写，已规范化格式）
    dn_lower        TEXT NOT NULL UNIQUE,   -- 大小写不敏感规范键（canonical_dn）
    parent_dn_lower TEXT NOT NULL,          -- 由 RDN 推导的父键
    attrs           TEXT NOT NULL,          -- JSON：{"cn": {"name": "cn", "values": ["Alice"]}}
    created         REAL NOT NULL,
    updated         REAL NOT NULL
);
CREATE INDEX idx_entries_parent ON entries(parent_dn_lower);
```

- `dn_lower` UNIQUE 是「条目已存在」的唯一判据（并发 Add 冲突由 SQLite 约束兜底 → 68）；
- `attrs` 的键是小写属性名，`name` 保留原始大小写，`values` 是字符串数组；
- ModifyDN 在一个事务里更新条目本身和全部后代：后代 DN 前缀按「相对 RDN + 新条目 RDN」
  重新拼接，`dn_lower` / `parent_dn_lower` 同步更新；
- 删除非叶子由 `count_children` 先检查（66）。

### 6.5 鉴权状态

每个连接维护 `bound_admin` / `bound_dn` 两个内存字段，仅在该连接线程内读写：

- admin bind 成功 → `bound_admin = True`；
- 匿名 bind、失败 bind、或重新 bind 为其它身份 → 清空；
- 写操作入口 `_require_write()`：配置了 `admin_password` 且 `bound_admin` 为假 → 50。

---

## 7. 运维

### 7.1 数据文件

- 默认 `data/ldap.db`（项目数据目录下），WAL 模式；
- 备份：停服务后拷走 `ldap.db`（以及存在时的 `ldap.db-wal` / `ldap.db-shm`）；
- 清空数据：停服务后删除 `ldap.db*`，重启即空库；没有内置迁移/导入工具。

### 7.2 日志

- 连接/断开：`[ldap] 客户端已连接 (host, port)` / `客户端已断开`（`verbose=true` 时）；
- 详细：`[ldap] peer messageID=N op=0x.. controls=K`（`verbose=true`）；
- 协议错误：`[ldap] peer 报文解码失败：...，断开连接`（WARN）；
- 未预期异常：ERROR + traceback，尽量回 80 other 后保持连接。

### 7.3 端口与监听

- 默认 `389`；Linux 下绑定 <1024 端口需要特权，测试/本地开发可换 `1389` 等；
- 端口在 `config.jsonc` 的 `projects[].services.ldap.port` 配置，或设置页改端口
  （运行中会就地重启，失败回滚旧端口）。

### 7.4 认证配置

- 生产语义建议配置 `admin_password`：匿名只能读，写必须 admin bind；
- 只做本地开发也可省略 `admin_password`（开放模式，匿名可读写）；
- 密码以明文写在 `config.jsonc`（与其它中间件的 `auth` 字段同口径），不要提交真实密码；
- 没有多用户、ACL、密码策略；admin 只有一个。

### 7.5 重启后的状态

- 条目全部在 SQLite，重启后保留（e2e 与进程内重启用例均覆盖）；
- 连接与 bind 状态在内存，重启后所有客户端需要重新连接/重新 bind；
- 运行期 Abandon 无状态，无未完成请求落盘。

---

## 8. 测试与覆盖

### 8.1 运行

```powershell
# 进程内：手写 BER 报文（不依赖 ldap3）
python -m unittest discover -s tests/ldap -t .

# e2e：真实 ldap3 客户端（临时 venv 安装，本机实测 ldap3 2.9.1）
python -m venv D:\tmp\ldap3-venv
D:\tmp\ldap3-venv\Scripts\python.exe -m pip install ldap3==2.9.1
D:\tmp\ldap3-venv\Scripts\python.exe -m unittest tests.e2e.test_ldap -v

# realenv 对比（模拟层；真实 OpenLDAP 容器见 docs/realenv/ldap.md）
$env:SQLITEANY_E2E_TARGET='sim'
python -m unittest tests.realenv.test_ldap -v
```

### 8.2 最近一次实测结果（2026-12-16）

| 命令 | 结果 |
| --- | --- |
| `python -m unittest discover -s tests/ldap -t .` | Ran **143** / **OK** |
| `ldap3-venv python -m unittest tests.e2e.test_ldap -v` | Ran **8** / **OK**（4.0s，ldap3 2.9.1） |
| `SQLITEANY_E2E_TARGET=sim ldap3-venv python -m unittest tests.realenv.test_ldap -v` | Ran **17** / **OK**（1.0s） |
| `SQLITEANY_E2E_TARGET=real ...` | 本机 Docker 引擎未启动 → 整类 SKIP（容器配置已写，见 `docs/realenv/ldap.md`） |
| 全量 `python run_tests.py --no-cov` | Ran **3339** / 通过 3307 / 失败 0 / errors 32（均为基础环境缺少可选客户端包，与 main 基线 3171 同族同数：3339 = 3171 + LDAP 143 + 跳过 25）；skipped 912 = 基线 887 + 新增 25 |

### 8.3 用例分布

| 文件 | 用例数 | 覆盖 |
| --- | ---: | --- |
| `tests/ldap/test_dn.py` | 28 | DN 解析/转义/多值 RDN/规范化/父 DN/非法语法 |
| `tests/ldap/test_bind.py` | 24 | 匿名/admin/错密码/空 DN 带密码/SASL/version/controls/Abandon/Unbind/Extended/开放模式/分包/粘包/长格式/非法帧 |
| `tests/ldap/test_search.py` | 34 | Root DSE、三种 scope、全部支持的过滤器、属性选择、typesOnly、sizeLimit、错误码 |
| `tests/ldap/test_write.py` | 51 | 鉴权守卫、Add/Del/Modify/ModifyDN（含子树）/Compare、重启持久化 |
| `tests/ldap/test_console.py` | 6 | 控制台只读 API、base 过滤、错误形态、静态页面 |
| `tests/e2e/test_ldap.py` | 8 | 真 ldap3：Bind/Root DSE/匿名写拒绝/完整 CRUD/ModifyDN 子树/错误码/StartTLS 53/重启持久化 |
| `tests/realenv/test_ldap.py` | 17 | OpenLDAP vs 模拟层双目标对比（sim 实测，real 容器未起时 skip） |

### 8.4 未覆盖

- 真实 OpenLDAP 容器对比（本机 Docker 未启动，仅给出 compose 与用例）；
- 大报文/慢连接下的超时与并发压力；
- 分页/排序等 controls 语义（明确不支持）；
- 二进制属性值（明确按 UTF-8 文本处理）。

---

## 9. 性能与容量

本实现没有做吞吐基准测试（避免把未测数字当承诺）；以下是按代码路径可推导的
复杂度与硬边界：

| 操作 | 复杂度 / 边界 |
| --- | --- |
| Bind | 一次 DN 解析 + `canonical_dn`；不查库 |
| Search scope=base | `dn_lower` UNIQUE 索引点查，O(log n) |
| Search scope=one | `parent_dn_lower` 索引等值查询，O(子条目数) |
| Search scope=sub | SQL 后缀匹配（`substr`）+ 全表扫描候选，O(n) 数据库行；过滤器在 Python 里逐条匹配 |
| 过滤器匹配 | 每条候选的属性值线性扫描；substrings 为 `str.find` |
| Add / Del / Modify | 单次 SQLite 写事务（`BEGIN IMMEDIATE`）；Modify 读-改-写在同一锁内 |
| ModifyDN | 事务内更新条目 + O(子树规模) 条后代 |
| 内存 | 每次 Search 把命中条目集合放进内存（sizeLimit 可提前截断，但候选列表仍全量加载） |
| 并发 | 每连接一线程；SQLite 单写者，写操作串行；WAL 下读不阻塞写 |
| 报文 | 单条 LDAPMessage 上限 8 MiB；响应同样按完整帧一次性 `sendall` |

性能上限与升级路径：

- **子树搜索全表扫描**：当前没有物化路径/祖先表，条目上万后 subtree 过滤会变慢；
  需要更大规模时可给 `entries` 加 `path` 列（或闭包表）并建索引。
- **写串行**：与其它中间件一致用单写锁 + WAL，适合本地开发/小规模内网，不是高并发
  目录服务；需要高并发读写时应换真实 OpenLDAP/389ds。
- **响应聚合**：Search 的命中的 `attrs` 已从 SQLite 反序列化到内存；超大条目/大属性
  会按 8 MiB 帧上限被客户端感知，服务端不流式分块。

---

## 10. 与真实 OpenLDAP 的差异清单

| 维度 | 本实现 | OpenLDAP |
| --- | --- | --- |
| schema | 无校验（只要求 `objectClass` 非空） | 强制 objectClass/属性 schema，未定义属性/类直接 65/17 |
| 认证方式 | simple bind：匿名 + 单 admin；SASL 回 7 | simple + SASL（EXTERNAL/DIGEST-MD5/GSSAPI 等） |
| 授权 | 配置密码后写需 admin，读匿名；无 ACL | 细粒度 ACL（按 DN/属性/操作） |
| Extended 操作 | 全部回 53（含 StartTLS/WhoAmI） | StartTLS/WhoAmI/Passwd 等可配置支持（WhoAmI 明确支持） |
| controls | 只解析不解释，critical 也忽略 | paged results / server-side sort / VLV / assert 等 |
| 过滤器 | and/or/not/eq/present/sub/ge/le；approx/extensible 回 53 | 另支持 approxMatch/extensibleMatch（依匹配规则） |
| 属性匹配规则 | 一律 caseIgnore（casefold） | 按 schema 的 matching rule（整数、DN、电话等） |
| 属性值编码 | UTF-8 文本（非法字节 U+FFFD） | OCTET STRING，可按属性语法存二进制/证书等 |
| DN 语法 | RFC 4514 子集：`descr`/OID、转义、多值 RDN；不支持 `;` 分隔旧式写法 | 完整 RFC 4514 + 服务器端宽松/严格策略 |
| Root DSE | 固定 6 个属性；`vendorName=SQLiteAnything` | 更多属性（`supportedControl`、`subschemaSubentry`、`entryDN` 等） |
| 引用 / 复制 / 集群 | 不支持 | 支持 referral、syncrepl、多主 |
| 结果码 4 sizeLimit | 支持（返回前 N 条 + Done 4） | 支持 |
| 空 DN + 非空密码 | 49 invalidCredentials（拒绝未认证 bind） | 默认同样拒绝（除非 allow bind_anon_cred） |
| Abandon | 无响应、忽略 | 真正取消在途操作（本实现单连接顺序执行） |
| 事务性 | 单操作原子（SQLite 事务）；Modify 多变更顺序应用后一次写回 | 单操作原子，支持更大范围后端事务 |

realenv 对比套件见 `docs/realenv/ldap.md`（本次 sim 17 条全部通过；真实侧因本机
Docker 引擎未启动按设计跳过）。

---

## 11. 扩展指南

### 11.1 新增一种 protocolOp

1. `server/ldap/core.py` 定义请求/响应 tag 常量，加进 `_RESPONSE_TAG`；
2. `_dispatch` 增加分支，实现解析 + 处理函数（返回 `(响应 tag, LDAPResult 字节)`）；
3. 需要新结果码时先在 `server/ldap/errors.py` 加常量与文案；
4. 解析统一用 `ber.Reader`，结构错误抛 `LdapError(PROTOCOL_ERROR, ...)`，
   业务错误抛对应结果码，`_handle_frame` 会回正确的 response tag；
5. 在 `tests/ldap/helper.py` 加手写 BER 编码函数与 `test_*.py` 用例（先红后绿）。

### 11.2 新增过滤器

1. `server/ldap/protocol.py` 的 `_parse_filter_reader` 识别新 tag（返回 `Filter`）；
2. `match_filter` 增加匹配分支（注意属性值 casefold 约定）；
3. `validate_filter` 白名单同步更新；
4. 若需要新匹配规则，先决定是都按 caseIgnore 还是为属性引入规则表；
5. 补 `tests/ldap/test_search.py` 用例（含空值、多值、组合嵌套）。

### 11.3 支持 controls（例如分页）

1. `_parse_controls` 已经在 `_handle_frame` 里解出 `(oid, critical, value)` 列表，
   目前只丢弃；把它传进 `_dispatch` 对应处理函数；
2. 未知且 `critical=TRUE` 的 control 按 RFC 回 12 unavailableCriticalExtension；
3. 响应 LDAPMessage 需要把 controls 编码回 `[0]` 字段（在 `protocol.encode_message`
   加可选参数）；
4. 分页状态建议存连接内存字典（cookie -> 游标），不要落库。

### 11.4 提升子树搜索性能

- 方案 A：`entries` 加 `path TEXT` 列（父路径前缀），建索引，scope=sub 用
  `path LIKE 'base/%'`（或 `base||','||...` 前缀）；
- 方案 B：单独的 `ancestors(entry_dn_lower, ancestor_dn_lower)` 闭包表，
  Add/Del/ModifyDN 时维护，查询按 ancestor 索引；
- 当前 `engine.search_scope` 的 SQL 已收口在一个函数里，替换实现不影响上层。

### 11.5 控制台扩展

- `server/console/ldap.py` 只读接口按 `_engine(middleware)` 取引擎：服务运行时复用
  `find_live_ldap` 的实例，离线时临时打开 `ldap.db`；
- 若加写接口，注意同时遵循 `admin_password` 语义（不要绕过鉴权直接写库），
  并保持控制台「服务未运行时 503」的 `_SERVICE_ROUTES` 守卫；
- `ui/ldap/index.js` 是独立 ESM 页面，改完在 `ui/assets/app.js` 的 `NAV` 里已登记。

### 11.6 改动时的注意事项

- 任何协议响应都必须带请求的 messageID；Search 无论成功失败都要以 SearchResultDone 收尾；
- 写操作失败必须回滚（`engine` 的 `_write` 上下文已统一回滚）；
- 新增结果码时同步更新 `docs/ldap.md` 第 3.3 节与 `docs/completeness.json`；
- 不要改动其它中间件目录（在途 PR 隔离约定）。

---

## 12. FAQ / 排错

**Q1：ldap3 的 `Server(get_info=ldap3.ALL)` 连不上或报 schema 错？**

本实现不发布 `subschemaSubentry` schema，请用 `get_info=ldap3.NONE`（或 `ldap3.BASE`）。
`get_info=ALL` 会让客户端额外去读不存在的 schema 条目。

**Q2：Add 回 32 noSuchObject？**

本实现按 RDN 推导父 DN，并要求父条目先存在。例如加 `cn=alice,ou=people,dc=example,dc=com`
之前要先有 `dc=com`、`dc=example,dc=com`、`ou=people,dc=example,dc=com`。

**Q3：Add 回 65 objectClassViolation？**

AddRequest 必须带 `objectClass` 且至少一个值；`objectClass` 为空列表也算缺失。
Modify 把 `objectClass` 删光、或 ModifyDN 删掉唯一 objectClass 值也会回 65。

**Q4：写操作回 50 insufficientAccessRights？**

配置了 `admin_password`，但当前连接没有先以 `admin_dn` + 正确密码 simple bind。
先 `conn.bind()` 管理员，或者本地开发时把 `admin_password` 清空走开放模式。

**Q5：Bind 回 49 invalidCredentials？**

- DN 或密码不匹配配置的 `admin_dn` / `admin_password`；
- 开放模式下 bind 了非空 DN（没有可校验密码）；
- DN 为空但密码非空（拒绝未认证 bind）。
注意 admin DN 比较大小写不敏感，但密码区分大小写。

**Q6：Bind 回 34 invalidDNSyntax？**

bind 的 name 不是合法 DN（缺 `=`、空属性名、非法转义等）。空字符串是合法的匿名 DN。

**Q7：Search 回 34 / 32？**

- base DN 语法错 → 34；
- base 条目不存在 → 32（Root DSE 的空 base 例外，永远存在）；
- 不支持的过滤器（`~=` 近似、extensibleMatch `:=`）→ 53。

**Q8：StartTLS / WhoAmI 返回 53？**

本实现不做任何扩展操作；要 TLS 请在客户端与服务之间加隧道/代理，或换真实 OpenLDAP。

**Q9：为什么 `sizeLimit` 的 Done 是 4 而不是 0？**

命中条目多于 `sizeLimit` 时，服务端返回前 N 条并在 SearchResultDone 回
`4 sizeLimitExceeded`（RFC 4511 语义），客户端可据此判断结果被截断。

**Q10：数据在哪、怎么备份/清空？**

`<项目数据目录>/ldap.db`（WAL）。停服务后拷走 `.db`（及 `-wal`/`-shm`）即备份；
删除 `ldap.db*` 重启即空库。控制台 `#/ldap` 可只读浏览当前条目。

**Q11：Windows 下日志中文乱码？**

`serve` 日志按 UTF-8 输出；在非 UTF-8 控制台查看时设置
`$env:PYTHONIOENCODING='utf-8'` 或直接看 `serve.log`。
