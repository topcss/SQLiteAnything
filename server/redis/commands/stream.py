"""Stream 命令族：XADD / XLEN / XRANGE / XREVRANGE / XREAD / XDEL / XTRIM
以及消费组第一批：XGROUP / XREADGROUP / XACK / XPENDING（summary）。

engine 里的条目形如 ``(id_bytes, [(field, value), ...])``，这里负责 RESP 形状
（``[id, [field, value, ...]]``）与参数校验。engine 解析 id 时直接 ``int()``，
非法输入会抛 ``ValueError``（最终变成 `ERR internal error`），因此命令层先按
格式校验 id，把错误转成 Redis 语义的 ``ReplyError``。

消费组语义与 ``redis:7.4`` 对齐（错误文案、``>`` 与具体 id 的投递规则）；
第二批（XPENDING extended / XCLAIM / XAUTOCLAIM / XINFO / BLOCK）见
``docs/redis.md`` 第 5 节，本层对未实现的形式显式报错，不返回假数据。
"""
from __future__ import annotations

import re
from typing import Callable

from ...resp import ReplyError, Simple
from ..util import check, check_min, parse_int, wrong_args

UNBALANCED_XREAD = (
    "ERR Unbalanced XREAD list of streams: for each stream key an ID or '$' "
    "must be specified.")
UNBALANCED_XREADGROUP = (
    "ERR Unbalanced 'xreadgroup' list of streams: for each stream key an ID or "
    "'>' must be specified.")
INVALID_ID = "ERR Invalid stream ID specified as stream command argument"
XREADGROUP_DOLLAR = (
    "ERR The $ ID is meaningless in the context of XREADGROUP: you want to read "
    "the history of this consumer by specifying a proper ID, or use the > ID to "
    "get new messages. The $ ID would just return an empty result set.")
XREADGROUP_PLUS = (
    "ERR The + ID is meaningless in the context of XREADGROUP: you want to read "
    "the history of this consumer by specifying a proper ID, or use the > ID to "
    "get new messages. The + ID would just return an empty result set.")
XPENDING_EXTENDED = (
    "ERR XPENDING extended form is not supported by SQLiteAnything yet; "
    "only the summary form (XPENDING key group) is available")

_ID_RE = re.compile(rb"^[0-9]+(?:-[0-9]+)?$")


# ---------------------------------------------------------------- 参数校验


def _check_stream_id(raw: bytes) -> None:
    """XREAD / XDEL 用的严格 id：``ms`` 或 ``ms-seq``，不允许 ``$`` / ``-`` / ``+``。"""
    if not _ID_RE.match(raw):
        raise ReplyError(INVALID_ID)


def _check_range_bound(raw: bytes) -> None:
    """XRANGE / XREVRANGE 的端点允许 ``-``（最小）与 ``+``（最大）。"""
    if raw in (b"-", b"+"):
        return
    _check_stream_id(raw)


def _check_xadd_id(raw: bytes) -> None:
    """XADD 的 id 额外允许 ``*``（自动）与 ``ms-*``（自动 seq）。"""
    if raw == b"*":
        return
    if raw.endswith(b"-*") and raw[:-2].isdigit():
        return
    _check_stream_id(raw)


def _parse_maxlen(args: list[bytes], index: int) -> tuple[int, int]:
    """解析 ``[~|=] n [LIMIT n]``，返回 ``(maxlen, 下一个待解析位置)``。"""
    approximate = False
    if index < len(args) and args[index] in (b"~", b"="):
        approximate = args[index] == b"~"
        index += 1
    if index >= len(args):
        raise ReplyError("ERR syntax error")
    maxlen = parse_int(args[index])
    index += 1
    if maxlen < 0:
        raise ReplyError("ERR The MAXLEN argument must be >= 0.")
    if approximate and index + 1 < len(args) and args[index].upper() == b"LIMIT":
        parse_int(args[index + 1])
        index += 2
    return maxlen, index


def _flatten(entries) -> list:
    """``[(id, [(f, v), ...]), ...]`` -> ``[[id, [f, v, ...]], ...]``。"""
    return [[entry_id, [item for pair in pairs for item in pair]]
            for entry_id, pairs in entries]


# ---------------------------------------------------------------- 命令


def cmd_xadd(sess, args: list[bytes]):
    check_min(args, 2, "xadd")
    key = args[0]
    index = 1
    nomkstream = False
    maxlen: int | None = None
    while index < len(args):
        token = args[index].upper()
        if token == b"NOMKSTREAM":
            nomkstream = True
            index += 1
        elif token == b"MAXLEN":
            maxlen, index = _parse_maxlen(args, index + 1)
        else:
            break
    if index >= len(args):
        raise wrong_args("xadd")
    id_spec = args[index]
    index += 1
    remaining = len(args) - index
    if remaining < 2 or remaining % 2:
        raise wrong_args("xadd")
    _check_xadd_id(id_spec)
    if nomkstream and not sess.engine.exists(key):
        return None
    fields = [(args[pos], args[pos + 1]) for pos in range(index, len(args), 2)]
    new_id = sess.engine.xadd(key, fields, id_spec)
    if maxlen is not None:
        sess.engine.xtrim(key, maxlen)
    return new_id


def cmd_xlen(sess, args: list[bytes]):
    check(args, 1, "xlen")
    return sess.engine.xlen(args[0])


def cmd_xrange(sess, args: list[bytes]):
    return _range(sess, args, "xrange", rev=False)


def cmd_xrevrange(sess, args: list[bytes]):
    return _range(sess, args, "xrevrange", rev=True)


def _range(sess, args: list[bytes], name: str, rev: bool):
    check_min(args, 3, name)
    key = args[0]
    start, end = (args[2], args[1]) if rev else (args[1], args[2])
    count = None
    if len(args) > 3:
        if len(args) != 5 or args[3].upper() != b"COUNT":
            raise ReplyError("ERR syntax error")
        count = parse_int(args[4])
    _check_range_bound(start)
    _check_range_bound(end)
    return _flatten(sess.engine.xrange(key, start, end, count, rev=rev))


def cmd_xread(sess, args: list[bytes]):
    """XREAD [COUNT n] [BLOCK ms] STREAMS key... id...

    暂不支持阻塞，BLOCK 视为 0 超时：给了 BLOCK 但没有新数据时直接返回 None。
    """
    check_min(args, 1, "xread")
    count: int | None = None
    index = 0
    found = False
    while index < len(args):
        token = args[index].upper()
        if token == b"COUNT" and index + 1 < len(args):
            count = parse_int(args[index + 1])
            index += 2
        elif token == b"BLOCK" and index + 1 < len(args):
            parse_int(args[index + 1])  # 不真正阻塞，仅校验格式
            index += 2
        elif token == b"STREAMS":
            index += 1
            found = True
            break
        else:
            raise ReplyError("ERR syntax error")
    if not found:
        raise ReplyError("ERR syntax error")
    rest = args[index:]
    if not rest or len(rest) % 2:
        raise ReplyError(UNBALANCED_XREAD)
    half = len(rest) // 2
    keys, ids = rest[:half], rest[half:]
    for raw in ids:
        if raw != b"$":
            _check_stream_id(raw)
    requests = list(zip(keys, ids))
    out = [[key, _flatten(entries)]
           for key, entries in sess.engine.xread(requests, count) if entries]
    if not out:
        return None
    if sess.resp_version >= 3:
        # RESP3 下 XREAD 的回复是 map（key -> 条目数组），与 Redis 7 一致。
        return {key: entries for key, entries in out}
    return out


def cmd_xdel(sess, args: list[bytes]):
    check_min(args, 2, "xdel")
    for raw in args[1:]:
        _check_stream_id(raw)
    return sess.engine.xdel(args[0], args[1:])


def cmd_xtrim(sess, args: list[bytes]):
    check_min(args, 2, "xtrim")
    if args[1].upper() != b"MAXLEN":
        raise ReplyError("ERR syntax error")
    maxlen, index = _parse_maxlen(args, 2)
    if index != len(args):
        raise ReplyError("ERR syntax error")
    return sess.engine.xtrim(args[0], maxlen)


def _check_group_id(raw: bytes) -> None:
    """XGROUP CREATE / SETID 的 id：``$`` 或严格 ``ms[-seq]``。"""
    if raw == b"$":
        return
    _check_stream_id(raw)


def _check_xreadgroup_id(raw: bytes) -> None:
    """XREADGROUP 的 id：``>`` 或严格 ``ms[-seq]``；``$``/``+`` 有专门文案。"""
    if raw == b"$":
        raise ReplyError(XREADGROUP_DOLLAR)
    if raw == b"+":
        raise ReplyError(XREADGROUP_PLUS)
    if raw != b">":
        _check_stream_id(raw)


def _xgroup_arity(sub: bytes) -> ReplyError:
    """真实 Redis 的复合命令名：``xgroup|create``。"""
    return wrong_args("xgroup|" + sub.decode("latin-1").lower())


def _xgroup_bad_sub(sub_raw: bytes) -> ReplyError:
    return ReplyError(
        f"ERR unknown subcommand or wrong number of arguments for "
        f"'{sub_raw.decode('latin-1')}'. Try XGROUP HELP.")


def cmd_xgroup(sess, args: list[bytes]):
    """XGROUP CREATE|DESTROY|CREATECONSUMER|DELCONSUMER|SETID ..."""
    check_min(args, 1, "xgroup")
    sub = args[0].upper()
    if sub == b"CREATE":
        if len(args) < 4:
            raise _xgroup_arity(sub)
        mkstream = False
        if len(args) == 5:
            if args[4].upper() != b"MKSTREAM":
                raise _xgroup_bad_sub(args[0])
            mkstream = True
        elif len(args) > 5:
            raise _xgroup_bad_sub(args[0])
        _check_group_id(args[3])
        sess.engine.xgroup_create(args[1], args[2], args[3], mkstream)
        return Simple("OK")
    if sub == b"DESTROY":
        if len(args) != 3:
            raise _xgroup_arity(sub)
        return sess.engine.xgroup_destroy(args[1], args[2])
    if sub == b"CREATECONSUMER":
        if len(args) != 4:
            raise _xgroup_arity(sub)
        return sess.engine.xgroup_createconsumer(args[1], args[2], args[3])
    if sub == b"DELCONSUMER":
        if len(args) != 4:
            raise _xgroup_arity(sub)
        return sess.engine.xgroup_delconsumer(args[1], args[2], args[3])
    if sub == b"SETID":
        if len(args) < 4:
            raise _xgroup_arity(sub)
        if len(args) > 4:
            raise _xgroup_bad_sub(args[0])
        _check_group_id(args[3])
        sess.engine.xgroup_setid(args[1], args[2], args[3])
        return Simple("OK")
    raise ReplyError(
        f"ERR unknown subcommand '{args[0].decode('latin-1')}'. Try XGROUP HELP.")


def cmd_xreadgroup(sess, args: list[bytes]):
    """XREADGROUP GROUP g c [COUNT n] [BLOCK ms] [NOACK] STREAMS key... id..."""
    check_min(args, 6, "xreadgroup")
    group: bytes | None = None
    consumer = b""
    count: int | None = None
    noack = False
    index = 0
    found = False
    while index < len(args):
        token = args[index].upper()
        if token == b"COUNT" and index + 1 < len(args):
            count = parse_int(args[index + 1])
            index += 2
        elif token == b"BLOCK" and index + 1 < len(args):
            parse_int(args[index + 1])  # 与 XREAD 一致：不真正阻塞，仅校验格式
            index += 2
        elif token == b"NOACK":
            noack = True
            index += 1
        elif token == b"GROUP" and index + 2 < len(args):
            group, consumer = args[index + 1], args[index + 2]
            index += 3
        elif token == b"STREAMS":
            index += 1
            found = True
            break
        else:
            raise ReplyError("ERR syntax error")
    if not found or group is None:
        raise wrong_args("xreadgroup")
    rest = args[index:]
    if len(rest) < 2:
        raise wrong_args("xreadgroup")
    if len(rest) % 2:
        raise ReplyError(UNBALANCED_XREADGROUP)
    half = len(rest) // 2
    keys, ids = rest[:half], rest[half:]
    for raw in ids:
        _check_xreadgroup_id(raw)
    out = sess.engine.xreadgroup(list(zip(keys, ids)), group, consumer, count, noack)
    if not out:
        return None
    shaped = [[key, _flatten(entries)] for key, entries in out]
    if sess.resp_version >= 3:
        return {key: entries for key, entries in shaped}
    return shaped


def cmd_xack(sess, args: list[bytes]):
    """XACK key group id... —— 删 PEL 行，返回实际确认的条数。"""
    check_min(args, 3, "xack")
    for raw in args[2:]:
        _check_stream_id(raw)
    return sess.engine.xack(args[0], args[1], args[2:])


def cmd_xpending(sess, args: list[bytes]):
    """XPENDING key group —— 只支持 summary；extended 形式明确报错。"""
    check_min(args, 2, "xpending")
    if len(args) != 2:
        raise ReplyError(XPENDING_EXTENDED)
    count, low, high, consumers = sess.engine.xpending_summary(args[0], args[1])
    return [count, low, high, [[name, num] for name, num in consumers]]


COMMANDS: dict[bytes, Callable] = {
    b"XADD": cmd_xadd,
    b"XLEN": cmd_xlen,
    b"XRANGE": cmd_xrange,
    b"XREVRANGE": cmd_xrevrange,
    b"XREAD": cmd_xread,
    b"XDEL": cmd_xdel,
    b"XTRIM": cmd_xtrim,
    b"XGROUP": cmd_xgroup,
    b"XREADGROUP": cmd_xreadgroup,
    b"XACK": cmd_xack,
    b"XPENDING": cmd_xpending,
}
