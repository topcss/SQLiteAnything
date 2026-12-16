"""InfluxDB 1.8 子集的 SQLite 存储引擎 + InfluxQL 执行（纯标准库）。

数据模型（一个 SQLite 文件 ``data/influxdb.db``，WAL）::

    databases(name PRIMARY KEY, created_ns)
    points(id, db, measurement, tags JSON, fields JSON, time_ns,
           UNIQUE(db, measurement, tags, time_ns))

- **一个点** = measurement + tag set + 纳秒时间戳；同一个 series 同一时间戳再写一次
  会**合并 field set**（新 field 覆盖同名旧值，其余保留）——与 InfluxDB 1.8 一致；
- **tag set 为空的点**也合法（``tags`` 存 ``{}``）；
- **数据库自动建**：``/write`` 写一个不存在的库会先建库（InfluxDB 1.8 行为）；
- **无 schema**：field 类型按 JSON 值保留（int / float / bool / string），不做
  field type conflict 校验（真实 1.8 会拒绝类型冲突的写入，这里后写的覆盖先写的，
  见 docs/influxdb.md 第 5 节）；
- **无 ``_internal`` 库**：``SHOW DATABASES`` 只列用户建的库。

线程模型与 Nacos/S3 一致：一个 :class:`InfluxEngine` 对应一条 SQLite 连接，
服务端每个连接一个引擎，控制台每个请求临时开一个。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterator

from .errors import InfluxError
from .lineprotocol import Point
from .query import (
    Condition,
    CreateDatabase,
    DeleteFrom,
    DropDatabase,
    DropMeasurement,
    Select,
    ShowDatabases,
    ShowFieldKeys,
    ShowMeasurements,
    ShowTagKeys,
    ShowTagValues,
)

__all__ = [
    "NS",
    "EPOCH_FACTORS",
    "InfluxEngine",
    "Row",
    "SCHEMA",
    "normalize_epoch",
    "format_timestamp",
    "parse_time_literal",
    "resolve_time_value",
]

#: 一秒的纳秒数
NS = 1_000_000_000

#: ``/query?epoch=`` 支持的单位 → 换算成纳秒的倍数
EPOCH_FACTORS = {
    "ns": 1,
    "u": 1000,
    "ms": 1000 * 1000,
    "s": 1000 * 1000 * 1000,
    "m": 60 * 1000 * 1000 * 1000,
    "h": 3600 * 1000 * 1000 * 1000,
}
_EPOCH_ALIASES = {"us": "u", "µ": "u"}

SCHEMA_VERSION = 1

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS databases(
         name TEXT PRIMARY KEY,
         created_ns INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS points(
         id INTEGER PRIMARY KEY AUTOINCREMENT,
         db TEXT NOT NULL,
         measurement TEXT NOT NULL,
         tags TEXT NOT NULL,
         fields TEXT NOT NULL,
         time_ns INTEGER NOT NULL,
         UNIQUE(db, measurement, tags, time_ns))""",
    "CREATE INDEX IF NOT EXISTS idx_influx_points_lookup"
    " ON points(db, measurement, time_ns)",
)

_OPEN_RETRIES = 40
_OPEN_RETRY_SLEEP = 0.05

_TIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})"
    r"(?:[Tt ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?)?"
    r"(Z|z|[+-]\d{2}:\d{2})?$"
)


# ---------------------------------------------------------------- 时间


def normalize_epoch(raw: str | None) -> str | None:
    """规整 ``/query?epoch=``；``None`` 表示返回 RFC3339 字符串。"""
    if raw is None or raw == "":
        return None
    text = raw.strip().lower()
    text = _EPOCH_ALIASES.get(text, text)
    if text not in EPOCH_FACTORS:
        raise ValueError(raw)
    return text


def format_timestamp(ns: int, epoch: str | None = None):
    """纳秒时间戳 → RFC3339Nano 字符串（默认）或按 ``epoch`` 换算的整数。"""
    value = int(ns)
    if epoch:
        unit = EPOCH_FACTORS[epoch]
        return value // unit if unit > 1 else value
    seconds, nanos = divmod(value, NS)
    moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    text = moment.strftime("%Y-%m-%dT%H:%M:%S")
    if nanos:
        text += "." + f"{nanos:09d}".rstrip("0")
    return text + "Z"


def parse_time_literal(text: str) -> int:
    """RFC3339（可带小数纳秒、日期、时区偏移）→ 纳秒时间戳；非法抛 ``ValueError``。"""
    match = _TIME_RE.match(text.strip())
    if match is None:
        raise ValueError(text)
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    fraction = (match.group(7) or "").ljust(9, "0")
    zone = match.group(8)
    moment = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    offset = 0
    if zone and zone not in ("Z", "z"):
        sign = 1 if zone[0] == "+" else -1
        offset = sign * (int(zone[1:3]) * 3600 + int(zone[4:6]) * 60)
    epoch_seconds = int(moment.timestamp()) - offset
    return epoch_seconds * NS + int(fraction)


def resolve_time_value(value) -> int:
    """WHERE 里 ``time`` 比较的右值 → 纳秒时间戳。

    支持：整数（直接当纳秒）、浮点（截断成整数）、字符串（RFC3339 或纯数字纳秒）。
    其它类型/非法格式抛 :class:`InfluxError`（HTTP 400）。
    """
    if isinstance(value, bool):
        raise InfluxError(f"invalid time literal: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return parse_time_literal(value)
        except ValueError:
            pass
        try:
            return int(value.strip())
        except ValueError:
            raise InfluxError(f"invalid time literal: {value!r}") from None
    raise InfluxError(f"invalid time literal: {value!r}")


# ---------------------------------------------------------------- 连接 / 序列化


def _is_lock_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _connect(path: str) -> sqlite3.Connection:
    """打开（必要时创建）数据文件；与 S3/Nacos 引擎相同的 PRAGMA 与 WAL 重试。"""
    is_memory = path == ":memory:"
    is_uri = path.startswith("file:")
    if not is_memory and not is_uri:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None, uri=is_uri)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if not is_memory:
            _enable_wal(conn)
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            conn.close()
        raise
    return conn


def _enable_wal(conn: sqlite3.Connection) -> None:
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    except (sqlite3.Error, TypeError, IndexError):  # pragma: no cover
        mode = ""
    if mode == "wal":
        return
    for attempt in range(_OPEN_RETRIES):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if attempt >= _OPEN_RETRIES - 1 or not _is_lock_error(exc):
                raise
            time.sleep(_OPEN_RETRY_SLEEP)


def _dump_json(value, *, sort_keys: bool = False) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=sort_keys,
                      separators=(",", ":"))


def tags_key(tags: dict[str, str]) -> str:
    """tag set 的规范 JSON（键排序，保证同一组 tag 的序列键一致）。"""
    return _dump_json(tags, sort_keys=True)


def _page(values: list, limit: int | None, offset: int | None) -> list:
    start = int(offset or 0)
    if limit is None:
        return values[start:]
    return values[start:start + int(limit)]


# ---------------------------------------------------------------- 行 / 条件


@dataclass
class Row:
    """一条解码后的点。"""

    time_ns: int
    tags: dict
    fields: dict
    row_id: int = 0


def _values_equal(actual, target) -> bool:
    if isinstance(actual, bool) or isinstance(target, bool):
        return isinstance(actual, bool) and isinstance(target, bool) and actual == target
    if isinstance(actual, (int, float)) and isinstance(target, (int, float)):
        if isinstance(actual, int) and isinstance(target, int):
            return actual == target  # 纳秒时间戳超过 float 精度，整数直接比
        return float(actual) == float(target)
    if isinstance(actual, str) and isinstance(target, str):
        return actual == target
    return False


def _compare(actual, op: str, target) -> bool:
    if actual is None:
        return False
    if op == "=":
        return _values_equal(actual, target)
    if op == "!=":
        return not _values_equal(actual, target)
    if isinstance(actual, bool) or isinstance(target, bool):
        return False
    if isinstance(actual, (int, float)) and isinstance(target, (int, float)):
        if isinstance(actual, int) and isinstance(target, int):
            left, right = actual, target
        else:
            left, right = float(actual), float(target)
    elif isinstance(actual, str) and isinstance(target, str):
        left, right = actual, target
    else:
        return False
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    raise InfluxError(f"unsupported operator: {op}")


def _matches(row: Row, conditions: list[Condition]) -> bool:
    for condition in conditions:
        if condition.column == "time":
            target = resolve_time_value(condition.value)
            if not _compare(row.time_ns, condition.op, target):
                return False
            continue
        if condition.column in row.tags:
            actual = row.tags[condition.column]
        elif condition.column in row.fields:
            actual = row.fields[condition.column]
        else:
            return False
        if not _compare(actual, condition.op, condition.value):
            return False
    return True


def field_type(value) -> str:
    """JSON 值 → Influx field type 名称。"""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    return "unknown"


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ---------------------------------------------------------------- 引擎


class InfluxEngine:
    """InfluxDB 子集存储引擎（一个实例 = 一条 SQLite 连接）。"""

    def __init__(self, path: str, *, create: bool = True) -> None:
        self.path = str(path)
        self._memory = self.path == ":memory:"
        if (not create and not self._memory
                and not self.path.startswith("file:")
                and not os.path.exists(self.path)):
            raise FileNotFoundError(f"InfluxDB 数据文件不存在：{self.path}")
        self._lock = threading.RLock()
        self._depth = 0
        self._conn: sqlite3.Connection | None = _connect(self.path)
        if create:
            self._ensure_schema()

    # ------------------------------------------------------------ 生命周期

    def _ensure_schema(self) -> None:
        for attempt in range(_OPEN_RETRIES):
            try:
                for statement in SCHEMA:
                    self._conn.execute(statement)  # type: ignore[union-attr]
                row = self._conn.execute("PRAGMA user_version").fetchone()  # type: ignore[union-attr]
                if row is None or int(row[0]) != SCHEMA_VERSION:
                    self._conn.execute(  # type: ignore[union-attr]
                        f"PRAGMA user_version={SCHEMA_VERSION}")
                return
            except sqlite3.OperationalError as exc:
                if attempt >= _OPEN_RETRIES - 1 or not _is_lock_error(exc):
                    raise
                time.sleep(_OPEN_RETRY_SLEEP)

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
            self._depth = 0
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    def __enter__(self) -> "InfluxEngine":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _conn_or_raise(self) -> sqlite3.Connection:
        conn = self._conn
        if conn is None:
            raise RuntimeError("InfluxEngine 已关闭")
        return conn

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._conn_or_raise()
            if self._depth:
                self._depth += 1
                try:
                    yield conn
                finally:
                    self._depth -= 1
                return
            conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield conn
            except BaseException:
                self._depth = 0
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            else:
                self._depth = 0
                try:
                    conn.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                    raise

    # ------------------------------------------------------------ 数据库

    def database_exists(self, name: str) -> bool:
        conn = self._conn_or_raise()
        row = conn.execute("SELECT 1 FROM databases WHERE name=?", (name,)).fetchone()
        return row is not None

    def _require_db(self, db: str | None) -> None:
        if not db:
            raise InfluxError("database name required")
        if not self.database_exists(db):
            raise InfluxError(f"database not found: {db}")

    def list_databases(self) -> list[str]:
        conn = self._conn_or_raise()
        rows = conn.execute("SELECT name FROM databases ORDER BY name").fetchall()
        return [str(row["name"]) for row in rows]

    def ensure_database(self, db: str) -> bool:
        """库不存在就建；返回是否新建。空库名抛错。"""
        if not db:
            raise InfluxError("database name required")
        with self._write() as conn:
            row = conn.execute("SELECT 1 FROM databases WHERE name=?", (db,)).fetchone()
            if row is not None:
                return False
            conn.execute(
                "INSERT INTO databases(name, created_ns) VALUES(?, ?)",
                (db, time.time_ns()))
            return True

    def create_database(self, name: str) -> None:
        if not name:
            raise InfluxError("database name required")
        with self._write() as conn:
            row = conn.execute("SELECT 1 FROM databases WHERE name=?", (name,)).fetchone()
            if row is not None:
                raise InfluxError(f"database already exists: {name}")
            conn.execute(
                "INSERT INTO databases(name, created_ns) VALUES(?, ?)",
                (name, time.time_ns()))

    def drop_database(self, name: str) -> None:
        if not name:
            raise InfluxError("database name required")
        with self._write() as conn:
            row = conn.execute("SELECT 1 FROM databases WHERE name=?", (name,)).fetchone()
            if row is None:
                raise InfluxError(f"database not found: {name}")
            conn.execute("DELETE FROM points WHERE db=?", (name,))
            conn.execute("DELETE FROM databases WHERE name=?", (name,))

    # ------------------------------------------------------------ 写入

    def write(self, db: str, points: list[Point]) -> int:
        """写一批点：库不存在自动建；同 series 同时间戳合并 field set。"""
        if not db:
            raise InfluxError("database is required")
        with self._write() as conn:
            row = conn.execute("SELECT 1 FROM databases WHERE name=?", (db,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO databases(name, created_ns) VALUES(?, ?)",
                    (db, time.time_ns()))
            for point in points:
                key = tags_key(point.tags)
                existing = conn.execute(
                    "SELECT id, fields FROM points WHERE db=? AND measurement=?"
                    " AND tags=? AND time_ns=?",
                    (db, point.measurement, key, int(point.time_ns))).fetchone()
                if existing is not None:
                    merged = json.loads(existing["fields"])
                    merged.update(point.fields)
                    conn.execute(
                        "UPDATE points SET fields=? WHERE id=?",
                        (_dump_json(merged), int(existing["id"])))
                else:
                    conn.execute(
                        "INSERT INTO points(db, measurement, tags, fields, time_ns)"
                        " VALUES(?,?,?,?,?)",
                        (db, point.measurement, key, _dump_json(point.fields),
                         int(point.time_ns)))
        return len(points)

    def drop_measurement(self, db: str | None, measurement: str) -> int:
        with self._write() as conn:
            self._require_db(db)
            cursor = conn.execute(
                "DELETE FROM points WHERE db=? AND measurement=?",
                (db, measurement))
            return int(cursor.rowcount or 0)

    def delete_points(self, db: str | None, measurement: str,
                      conditions: list[Condition]) -> int:
        with self._write() as conn:
            self._require_db(db)
            rows = self._load_rows(conn, db, measurement)
            ids = [row.row_id for row in rows if _matches(row, conditions)]
            for row_id in ids:
                conn.execute("DELETE FROM points WHERE id=?", (row_id,))
            return len(ids)

    # ------------------------------------------------------------ 读取辅助

    def _load_rows(self, conn: sqlite3.Connection, db: str,
                   measurement: str) -> list[Row]:
        # ponytail: 按 (db, measurement) 全取再在 Python 里过滤；数据量到百万级时
        # 把 time 范围下推成 SQL BETWEEN 并给 tags 建索引。
        cursor = conn.execute(
            "SELECT id, tags, fields, time_ns FROM points"
            " WHERE db=? AND measurement=? ORDER BY time_ns, id",
            (db, measurement))
        rows: list[Row] = []
        for record in cursor.fetchall():
            rows.append(Row(
                time_ns=int(record["time_ns"]),
                tags=json.loads(record["tags"]),
                fields=json.loads(record["fields"]),
                row_id=int(record["id"])))
        return rows

    def _matching_rows(self, db: str | None, measurement: str,
                       conditions: list[Condition]) -> list[Row]:
        self._require_db(db)
        conn = self._conn_or_raise()
        rows = self._load_rows(conn, db, measurement)  # type: ignore[arg-type]
        if not conditions:
            return rows
        return [row for row in rows if _matches(row, conditions)]

    def _measurement_names(self, db: str) -> list[str]:
        conn = self._conn_or_raise()
        rows = conn.execute(
            "SELECT DISTINCT measurement FROM points WHERE db=?"
            " ORDER BY measurement", (db,)).fetchall()
        return [str(row["measurement"]) for row in rows]

    # ------------------------------------------------------------ 语句执行

    def execute_statement(self, db: str | None, statement, *,
                          epoch: str | None = None) -> dict:
        """执行一条已解析的语句，返回要并进 ``results[i]`` 的字段。

        出错抛 :class:`InfluxError`（API 层转 400）。
        """
        if isinstance(statement, CreateDatabase):
            self.create_database(statement.name)
            return {}
        if isinstance(statement, DropDatabase):
            self.drop_database(statement.name)
            return {}
        if isinstance(statement, DropMeasurement):
            self.drop_measurement(db, statement.name)
            return {}
        if isinstance(statement, DeleteFrom):
            self.delete_points(db, statement.measurement, statement.where)
            return {}
        if isinstance(statement, ShowDatabases):
            return self._show_databases()
        if isinstance(statement, ShowMeasurements):
            return self._show_measurements(db, statement.limit, statement.offset)
        if isinstance(statement, ShowTagKeys):
            return self._show_tag_keys(db, statement.measurement,
                                       statement.limit, statement.offset)
        if isinstance(statement, ShowFieldKeys):
            return self._show_field_keys(db, statement.measurement,
                                         statement.limit, statement.offset)
        if isinstance(statement, ShowTagValues):
            return self._show_tag_values(db, statement.measurement, statement.keys,
                                         statement.limit, statement.offset)
        if isinstance(statement, Select):
            return self._select(db, statement, epoch)
        raise InfluxError(f"unsupported statement: {type(statement).__name__}")

    # ------------------------------------------------------------ SHOW

    @staticmethod
    def _series(name: str, columns: list[str], values: list[list]) -> dict:
        return {"name": name, "columns": columns, "values": values}

    def _show_databases(self) -> dict:
        names = self.list_databases()
        if not names:
            return {}
        return {"series": [self._series(
            "databases", ["name"], [[name] for name in names])]}

    def _show_measurements(self, db: str | None, limit: int | None,
                           offset: int | None) -> dict:
        self._require_db(db)
        names = _page(self._measurement_names(db), limit, offset)  # type: ignore[arg-type]
        if not names:
            return {}
        return {"series": [self._series(
            "measurements", ["name"], [[name] for name in names])]}

    def _show_tag_keys(self, db: str | None, measurement: str | None,
                       limit: int | None, offset: int | None) -> dict:
        self._require_db(db)
        conn = self._conn_or_raise()
        names = [measurement] if measurement else self._measurement_names(db)  # type: ignore[arg-type]
        series: list[dict] = []
        for name in names:
            keys: set[str] = set()
            for row in self._load_rows(conn, db, name):  # type: ignore[arg-type]
                keys.update(row.tags.keys())
            values = _page([[key] for key in sorted(keys)], limit, offset)
            if values:
                series.append(self._series(name, ["tagKey"], values))
        return {"series": series} if series else {}

    def _show_field_keys(self, db: str | None, measurement: str | None,
                         limit: int | None, offset: int | None) -> dict:
        self._require_db(db)
        conn = self._conn_or_raise()
        names = [measurement] if measurement else self._measurement_names(db)  # type: ignore[arg-type]
        series: list[dict] = []
        for name in names:
            types: dict[str, str] = {}
            for row in self._load_rows(conn, db, name):  # type: ignore[arg-type]
                for key, value in row.fields.items():
                    types[key] = field_type(value)
            values = _page([[key, types[key]] for key in sorted(types)],
                           limit, offset)
            if values:
                series.append(self._series(name, ["fieldKey", "fieldType"], values))
        return {"series": series} if series else {}

    def _show_tag_values(self, db: str | None, measurement: str | None,
                         keys: list[str], limit: int | None,
                         offset: int | None) -> dict:
        self._require_db(db)
        conn = self._conn_or_raise()
        names = [measurement] if measurement else self._measurement_names(db)  # type: ignore[arg-type]
        series: list[dict] = []
        for name in names:
            found: dict[str, set[str]] = {key: set() for key in keys}
            for row in self._load_rows(conn, db, name):  # type: ignore[arg-type]
                for key in keys:
                    if key in row.tags:
                        found[key].add(row.tags[key])
            values: list[list] = []
            for key in keys:
                for value in sorted(found[key]):
                    values.append([key, value])
            values = _page(values, limit, offset)
            if values:
                series.append(self._series(name, ["key", "value"], values))
        return {"series": series} if series else {}

    # ------------------------------------------------------------ SELECT

    def _select(self, db: str | None, statement: Select,
                epoch: str | None) -> dict:
        rows = self._matching_rows(db, statement.measurement, statement.where)
        aggregate_items = [item for item in statement.items
                           if item.kind == "aggregate"]
        raw_items = [item for item in statement.items if item.kind in ("field", "all")]
        if aggregate_items:
            if any(item.kind == "all" or item.name != "time" for item in raw_items):
                raise InfluxError(
                    "mixing aggregate and non-aggregate queries is not supported")
        if not rows:
            return {}
        if aggregate_items:
            return self._aggregate_series(statement, rows, epoch)
        return self._raw_series(statement, rows, epoch)

    def _raw_series(self, statement: Select, rows: list[Row],
                    epoch: str | None) -> dict:
        lookup: list[tuple[str, str]] = []
        for item in statement.items:
            if item.kind == "field" and item.name == "time":
                continue  # time 列恒在第一位，不重复输出
            if item.kind == "all":
                keys: set[str] = set()
                for row in rows:
                    keys.update(row.tags.keys())
                    keys.update(row.fields.keys())
                for key in sorted(keys):
                    lookup.append((key, key))
            else:
                lookup.append((item.name, item.alias or item.name))
        columns = ["time"] + [out for _, out in lookup]
        ordered = list(reversed(rows)) if statement.desc else list(rows)
        ordered = _page(ordered, statement.limit, statement.offset)
        values: list[list] = []
        for row in ordered:
            line: list = [format_timestamp(row.time_ns, epoch)]
            for name, _ in lookup:
                if name in row.tags:
                    line.append(row.tags[name])
                elif name in row.fields:
                    line.append(row.fields[name])
                else:
                    line.append(None)
            values.append(line)
        return {"series": [self._series(statement.measurement, columns, values)]}

    def _aggregate_series(self, statement: Select, rows: list[Row],
                          epoch: str | None) -> dict:
        # 每个输出列： (输出列名, 函数名, 字段名)
        specs: list[tuple[str, str, str]] = []
        for item in statement.items:
            if item.kind != "aggregate":
                continue
            func = item.func or ""
            if item.name == "*":
                if func != "count":
                    raise InfluxError(f"{func}(*) 未支持（只支持 count(*)）")
                keys = sorted({key for row in rows for key in row.fields})
                for key in keys:
                    name = item.alias if (item.alias and len(keys) == 1) \
                        else f"{func}_{key}"
                    specs.append((name, func, key))
                continue
            specs.append((item.alias or func, func, item.name))
        if not specs:
            return {}
        results: list = []
        selector_time: int | None = None
        for _, func, field in specs:
            entries = [row for row in rows if field in row.fields]
            value = self._aggregate(func, field, entries)
            if func in ("first", "last") and entries:
                picked = entries[0] if func == "first" else entries[-1]
                if selector_time is None:
                    selector_time = picked.time_ns
            results.append(value)
        if selector_time is not None:
            time_value = selector_time
        else:
            time_value = 0
        columns = ["time"] + [name for name, _, _ in specs]
        row = [format_timestamp(time_value, epoch)] + results
        return {"series": [self._series(statement.measurement, columns, [row])]}

    @staticmethod
    def _aggregate(func: str, field: str, entries: list[Row]):
        values = [row.fields[field] for row in entries]
        if func == "count":
            return len(values)
        if func in ("first", "last"):
            if not values:
                return None
            return values[0] if func == "first" else values[-1]
        numeric = [value for value in values if _is_number(value)]
        if values and len(numeric) != len(values):
            raise InfluxError(
                f"unsupported type for {func}(): field {field!r} 不是数值")
        if not numeric:
            return None
        if func == "mean":
            return sum(numeric) / len(numeric)
        if func == "sum":
            return sum(numeric)
        if func == "min":
            return min(numeric)
        if func == "max":
            return max(numeric)
        raise InfluxError(f"unsupported function: {func}()")

    # ------------------------------------------------------------ 控制台只读接口

    def overview(self) -> dict:
        """控制台概览：库 → measurement 数 / 点数。"""
        conn = self._conn_or_raise()
        rows = conn.execute(
            "SELECT d.name AS name,"
            " (SELECT COUNT(*) FROM points p WHERE p.db = d.name) AS points,"
            " (SELECT COUNT(DISTINCT p.measurement) FROM points p"
            "   WHERE p.db = d.name) AS measurements"
            " FROM databases d ORDER BY d.name").fetchall()
        databases = [{
            "name": str(row["name"]),
            "points": int(row["points"]),
            "measurements": int(row["measurements"]),
        } for row in rows]
        return {
            "databases": databases,
            "measurements": sum(item["measurements"] for item in databases),
            "points": sum(item["points"] for item in databases),
        }

    def measurements(self, db: str) -> list[dict]:
        """一个库里的 measurement 列表：点数、tag key 列表、field key 列表。"""
        self._require_db(db)
        conn = self._conn_or_raise()
        out: list[dict] = []
        for name in self._measurement_names(db):
            rows = self._load_rows(conn, db, name)
            tag_keys: set[str] = set()
            field_keys: dict[str, str] = {}
            for row in rows:
                tag_keys.update(row.tags.keys())
                for key, value in row.fields.items():
                    field_keys[key] = field_type(value)
            out.append({
                "name": name,
                "points": len(rows),
                "tagKeys": sorted(tag_keys),
                "fieldKeys": [
                    {"name": key, "type": field_keys[key]}
                    for key in sorted(field_keys)
                ],
            })
        return out

    def read_points(self, db: str, measurement: str, *,
                    limit: int = 50, offset: int = 0,
                    desc: bool = False) -> dict:
        """只读分页读取一个 measurement 的原始点（控制台浏览用）。"""
        self._require_db(db)
        conn = self._conn_or_raise()
        rows = self._load_rows(conn, db, measurement)
        ordered = list(reversed(rows)) if desc else rows
        total = len(rows)
        page = ordered[max(0, offset):max(0, offset) + max(0, limit)]
        return {
            "total": total,
            "offset": max(0, offset),
            "limit": max(0, limit),
            "points": [{
                "time": row.time_ns,
                "timeText": format_timestamp(row.time_ns),
                "tags": row.tags,
                "fields": row.fields,
            } for row in page],
        }
