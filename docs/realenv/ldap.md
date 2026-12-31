# LDAP 真实环境对齐（OpenLDAP 1.5.0 / sim-only 实测）

## 环境

| 项 | 值 |
| --- | --- |
| 真实端点 | `127.0.0.1:1389`，`osixia/openldap:1.5.0` 容器（`realenv/docker-compose.yml` 的 `ldap` 服务） |
| 真实配置 | `LDAP_DOMAIN=example.org`、`LDAP_BASE_DN=dc=example,dc=org`、admin `cn=admin,dc=example,dc=org` / `adminsecret`、`LDAP_TLS=false` |
| 模拟层 | `ParityCase` 自动起 `python main.py serve` 子进程 + 随机端口；`SERVICE_OPTIONS` 注入相同 admin DN/密码/naming_contexts |
| 客户端 | `ldap3`（临时 venv 安装，本机实测 **2.9.1**） |
| 对比用例 | `tests/realenv/test_ldap.py`，共 **17 条**（C 连接 3、M 元数据/写 11、D 持久化/比较 2、文档化缺口 1） |
| 本次运行目标 | **仅 sim**（本机 `docker ps` 报 Docker Desktop Linux Engine 未启动，真实容器未起；`SQLITEANY_E2E_TARGET=real` 会按 `ParityCase` 设计整类 SKIP） |

环境变量覆盖：`SQLITEANY_REAL_LDAP_PORT`、`SQLITEANY_REAL_LDAP_ADMIN_DN`、
`SQLITEANY_REAL_LDAP_ADMIN_PASSWORD`、`SQLITEANY_REAL_LDAP_BASE_DN`（见
`realenv/endpoints.py`）。

## 结果（2026-12-16）

| 命令 | 结果 |
| --- | --- |
| `SQLITEANY_E2E_TARGET='sim' python -m unittest tests.realenv.test_ldap -v` | Ran 17 / **OK**（1.0s，ldap3 2.9.1） |
| `SQLITEANY_E2E_TARGET='real' python -m unittest tests.realenv.test_ldap -v` | 未执行（Docker 引擎未启动；按设计整类 skip，不误报失败） |
| `python -m unittest tests.e2e.test_ldap`（真 ldap3 子进程） | Ran 8 / **OK**（4.0s） |
| `python -m unittest discover -s tests/ldap -t .` | Ran 143 / **OK** |

真实侧复现步骤（容器可起时）：

```powershell
docker compose -f realenv/docker-compose.yml up -d ldap
python realenv/health.py --only ldap
$env:SQLITEANY_E2E_TARGET='real'
python -m unittest tests.realenv.test_ldap -v
python realenv/check_clean.py
```

## 用例清单（17 条）

| 编号 | 用例 | 断言（两边可观察行为一致） |
| --- | --- | --- |
| C01 | 匿名 bind | anonymous simple bind 成功 |
| C02 | admin bind / 错密码 | admin 成功；错密码 `result=49` |
| C03 | Root DSE | `namingContexts` 含 `dc=example,dc=org`；`supportedLDAPVersion=[3]` |
| M01 | Add + 三种 scope | LEVEL 只回直接子条目；SUBTREE 含 base；BASE 只回叶子 |
| M02 | 过滤器 | equality 大小写不敏感、and/or/not、present、initial/any/final substrings |
| M03 | 属性选择 / typesOnly | `uid` 只回 uid、`1.1` 无属性、`*` 含全部用户属性、typesOnly 值为空 |
| M04 | Modify | add/delete/replace 值；Compare 验证结果 |
| M05 | Modify delete 缺失属性 | `result=16` |
| M06 | ModifyDN 改名 + 移动 | 旧 DN 32、新 DN 存在、newSuperior 移动成功 |
| M07 | ModifyDN deleteoldrdn=false | cn 同时保留新旧值 |
| M08 | ModifyDN 移动子树 | 后代 DN 随父 DN 更新 |
| M09 | Delete 叶子/非叶子 | 非叶子 66；删叶子成功；再查 32 |
| M10 | Add 错误码 | 重复 68、缺父 32、非法 DN 34 |
| M11 | Search 缺 base | `result=32` |
| D01 | Compare | 6 compareTrue / 5 compareFalse / 多值第二个值命中 |
| D02 | 重连持久化 | 断开重连后条目仍在（模拟层同一数据文件；真实侧容器内存仍在） |
| X01 | WhoAmI 扩展操作 | **documented gap**：真实 OpenLDAP 回 `result=0`；模拟层回 `53 unwillingToPerform` |

## 差异表

| # | 现象 | 真实 OpenLDAP | 模拟层 | 处理 |
| ---: | --- | --- | --- | --- |
| 1 | WhoAmI `1.3.6.1.4.1.4203.1.11.3` | 支持，ExtendedResponse success | 所有 ExtendedRequest 回 53 | 明确记为 documented gap（`test_x01_extended_whoami_documented_gap`，真实侧断言 0，模拟层断言 53）；docs/ldap.md 第 5 节 |
| 2 | StartTLS | 可配置支持 | 53 unwillingToPerform | 文档化；本实现纯 TCP 不做 TLS |
| 3 | schema 校验 | 强制 objectClass/属性 schema | 只要求 objectClass 非空 | 文档化；用例只用标准 schema 属性，避免依赖差异 |
| 4 | 属性值匹配规则 | 按 schema matching rule | 一律 caseIgnore | 用例只测两边都 caseIgnore 的 `uid/cn/sn/mail/description` |
| 5 | 匿名可写 | 默认 ACL 拒绝匿名写 | 配置 admin_password 后写需 admin（50） | 用例统一以 admin 身份绑定后操作；匿名只读测试在进程内/e2e 覆盖 |

已核对一致、未改实现的点：匿名/admin simple bind 与 49、Root DSE 的 `namingContexts` 与
`supportedLDAPVersion`、base/one/sub 三种 scope、equality/and/or/not/present/substrings（初/中/尾）、
属性选择 `uid`/`1.1`/`*` 与 typesOnly、Modify add/delete/replace、delete 缺失属性 16、
ModifyDN 改名/保留旧 RDN/移动/子树更新、Delete 非叶子 66 与叶子删除、Add 重复 68/缺父 32/
非法 DN 34、Search 缺 base 32、Compare 6/5 与多值、重连后条目可见。

## Documented gap（真实可用、模拟层明确不支持）

| 能力 | 真实 OpenLDAP | 模拟层（明确缺口） | 用例 |
| --- | --- | --- | --- |
| WhoAmI 扩展操作 | 返回 success + 身份信息 | `53 unwillingToPerform` | `test_x01_extended_whoami_documented_gap` |
| StartTLS | 配置 TLS 后升级连接 | `53 unwillingToPerform` | 文档第 5 节 |
| SASL 认证 | DIGEST-MD5/GSSAPI/EXTERNAL 等 | `7 authMethodNotSupported` | 进程内 `test_sasl_auth_method_not_supported` |
| paged results / sort controls | 支持 RFC 2696 等 | 忽略 controls | 文档第 5 节 |
| schema 发布与校验 | 强制 schema | 无 schema（`get_info=NONE` 客户端可用） | 文档第 5/10 节 |

另有文档已列、本次未测的边界：approxMatch/extensibleMatch 过滤器（模拟层 53）、
复制/集群/referral、二进制属性、TLS/LDAPS（636）。

## 未对齐 / 风险

- **真实侧未实测**：本机 Docker Desktop 引擎未启动（`docker ps` 连接命名管道失败），
  本次只验证 sim 目标与进程内/e2e 用例；容器配置、health/check_clean 与真实分支已写好，
  Docker 可用后按上面复现步骤跑一遍即可补上真实侧结果。
- `tests/realenv/test_ldap.py` 的 sim 侧初始化会建 `dc=org` 与
  `dc=example,dc=org`；真实 OpenLDAP 容器启动时已由镜像创建，因此 setUpClass 仅在
  `not is_real` 时 seed（重复创建时按 68 幂等跳过）。
- 真实 OpenLDAP 默认 ACL 可能禁止匿名读（取决于镜像配置）；对比用例全部以 admin bind
  后操作，不依赖匿名读权限。
- `check_clean.py` 的 LDAP 残留检查查 `parity-*` 前缀的首个 RDN（`ou=parity-ldap-*`）。
