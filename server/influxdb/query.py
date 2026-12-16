"""InfluxQL 迷你解析器（第一版，只覆盖 1.8 HTTP API 的实用子集）。

不引第三方库、不做完整 SQL，只认这些语句（关键字大小写不敏感）：

- ``CREATE DATABASE x`` / ``DROP DATABASE x`` / ``DROP MEASUREMENT m``
- ``DELETE FROM m [WHERE <tag/time 条件>]``
- ``SHOW DATABASES`` / ``SHOW MEASUREMENTS [LIMIT n] [OFFSET n]``
- ``SHOW TAG KEYS [FROM m]`` / ``SHOW FIELD KEYS [FROM m]``
- ``SHOW TAG VALUES [FROM m] WITH KEY = "k"``（也支持 ``IN ("a","b")``）
- ``SELECT <fields|*|聚合函数> FROM m [WHERE ...] [ORDER BY time ASC|DESC]
  [LIMIT n] [OFFSET n]``

聚合函数：``count`` / ``mean`` / ``sum`` / ``min`` / ``max`` / ``first`` / ``last``。

明确不支持（抛 :class:`QueryError`，由 API 转成 HTTP 400，不假装成功）：
``GROUP BY``（含 ``GROUP BY time``）、``SELECT ... INTO``、``OR`` 条件、括号、
正则 ``=~`` / ``!~``、``SLIMIT`` / ``SOFFSET``、以及上面列表之外的任何语句/函数。
多个语句用 ``;`` 分隔，逐条执行，``statement_id`` 从 0 递增。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .errors import QueryError

__all__ = [
    "AGGREGATES",
    "Condition",
    "SelectItem",
    "Select",
    "CreateDatabase",
    "DropDatabase",
    "DropMeasurement",
    "DeleteFrom",
    "ShowDatabases",
    "ShowMeasurements",
    "ShowTagKeys",
    "ShowFieldKeys",
    "ShowTagValues",
    "parse_query",
    "split_statements",
]

#: 支持的聚合函数（小写）
AGGREGATES = ("count", "mean", "sum", "min", "max", "first", "last")


# ---------------------------------------------------------------- AST


@dataclass
class Condition:
    """WHERE 里的一个比较：``column op literal``。"""

    column: str
    op: str
    value: object


@dataclass
class SelectItem:
    """SELECT 列表里的一项。

    ``kind``：``all``（``*``）/ ``field``（裸字段或 tag）/ ``aggregate``；
    ``name``：字段名或 ``*``；``func``：聚合函数名；``alias``：``AS`` 别名。
    """

    kind: str
    name: str
    func: str | None = None
    alias: str | None = None


@dataclass
class Select:
    measurement: str
    items: list[SelectItem] = field(default_factory=list)
    where: list[Condition] = field(default_factory=list)
    desc: bool = False
    limit: int | None = None
    offset: int | None = None


@dataclass
class CreateDatabase:
    name: str


@dataclass
class DropDatabase:
    name: str


@dataclass
class DropMeasurement:
    name: str


@dataclass
class DeleteFrom:
    measurement: str
    where: list[Condition] = field(default_factory=list)


@dataclass
class ShowDatabases:
    pass


@dataclass
class ShowMeasurements:
    limit: int | None = None
    offset: int | None = None


@dataclass
class ShowTagKeys:
    measurement: str | None = None
    limit: int | None = None
    offset: int | None = None


@dataclass
class ShowFieldKeys:
    measurement: str | None = None
    limit: int | None = None
    offset: int | None = None


@dataclass
class ShowTagValues:
    measurement: str | None = None
    keys: list[str] = field(default_factory=list)
    limit: int | None = None
    offset: int | None = None


# ---------------------------------------------------------------- 词法


@dataclass
class Token:
    kind: str
    value: str
    text: str


_TOKEN_RE = re.compile(
    r"(?P<ws>\s+)"
    r"|(?P<qident>\"(?:\\.|[^\"\\])*\")"
    r"|(?P<string>'(?:\\.|[^'\\])*')"
    r"|(?P<regex>/(?:\\.|[^/\\])*/)"
    r"|(?P<number>-?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?)"
    r"|(?P<ident>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<op>=~|!~|!=|<>|<=|>=|=|<|>)"
    r"|(?P<punct>[(),.;*])"
)


def _token_unescape(text: str, quote: str) -> str:
    """去掉首尾引号并反解 ``\\x``（只反解引号与反斜杠）。"""
    inner = text[1:-1]
    out: list[str] = []
    index = 0
    while index < len(inner):
        char = inner[index]
        if char == "\\" and index + 1 < len(inner):
            nxt = inner[index + 1]
            if nxt in (quote, "\\"):
                out.append(nxt)
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def tokenize(text: str) -> list[Token]:
    """把一条语句切成 token 列表（末尾补 ``eof``）。"""
    tokens: list[Token] = []
    index = 0
    length = len(text)
    while index < length:
        match = _TOKEN_RE.match(text, index)
        if match is None:
            raise QueryError(f"found {text[index]!r}, unexpected character")
        kind = match.lastgroup or ""
        raw = match.group(0)
        index = match.end()
        if kind == "ws":
            continue
        if kind == "qident":
            tokens.append(Token("qident", _token_unescape(raw, '"'), raw))
        elif kind == "string":
            tokens.append(Token("string", _token_unescape(raw, "'"), raw))
        else:
            tokens.append(Token(kind, raw, raw))
    tokens.append(Token("eof", "", ""))
    return tokens


# ---------------------------------------------------------------- 语法


class _Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.pos = 0

    # -------------------------------------------------- 基础操作

    def peek(self, offset: int = 0) -> Token:
        index = self.pos + offset
        if index >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[index]

    def next(self) -> Token:
        token = self.peek()
        if token.kind != "eof":
            self.pos += 1
        return token

    def at_end(self) -> bool:
        return self.peek().kind == "eof"

    def peek_word(self, *words: str) -> bool:
        token = self.peek()
        if token.kind != "ident":
            return False
        return token.value.upper() in {word.upper() for word in words}

    def match_word(self, *words: str) -> str | None:
        if self.peek_word(*words):
            return self.next().value.upper()
        return None

    def expect_word(self, word: str) -> None:
        if not self.match_word(word):
            token = self.peek()
            raise QueryError(f"found {token.text or 'EOF'}, expected {word.upper()}")

    def expect_ident(self, what: str) -> str:
        token = self.peek()
        if token.kind in ("ident", "qident"):
            self.next()
            return token.value
        raise QueryError(f"found {token.text or 'EOF'}, expected {what}")

    def expect_punct(self, char: str) -> None:
        token = self.peek()
        if token.kind == "punct" and token.value == char:
            self.next()
            return
        raise QueryError(f"found {token.text or 'EOF'}, expected {char}")

    def expect_int(self, what: str) -> int:
        token = self.next()
        if token.kind != "number" or not re.fullmatch(r"\d+", token.value):
            raise QueryError(f"found {token.text or 'EOF'}, expected {what}")
        return int(token.value)

    def parse_limit_offset(self) -> tuple[int | None, int | None]:
        limit: int | None = None
        offset: int | None = None
        while not self.at_end():
            if limit is None and self.match_word("LIMIT"):
                limit = self.expect_int("LIMIT 整数")
                continue
            if offset is None and self.match_word("OFFSET"):
                offset = self.expect_int("OFFSET 整数")
                continue
            if self.peek_word("SLIMIT", "SOFFSET"):
                raise QueryError("SLIMIT/SOFFSET 未支持")
            token = self.peek()
            raise QueryError(f"found {token.text or 'EOF'}, expected LIMIT/OFFSET")
        return limit, offset

    # -------------------------------------------------- 语句

    def parse_statement(self):
        token = self.peek()
        if token.kind != "ident":
            raise QueryError(f"found {token.text or 'EOF'}, expected SELECT/SHOW/...")
        word = token.value.upper()
        if word == "SELECT":
            self.next()
            return self.parse_select()
        self.next()
        if word == "CREATE":
            return self.parse_create()
        if word == "DROP":
            return self.parse_drop()
        if word == "DELETE":
            return self.parse_delete()
        if word == "SHOW":
            return self.parse_show()
        raise QueryError(f"不支持的语句 {token.value}（第一版只支持 SELECT/SHOW/"
                         f"CREATE DATABASE/DROP DATABASE/DROP MEASUREMENT/DELETE）")

    def parse_create(self):
        self.expect_word("DATABASE")
        name = self.expect_ident("database name")
        if not self.at_end():
            token = self.peek()
            raise QueryError(
                f"CREATE DATABASE 不支持附加子句 {token.text}"
                f"（retention policy 等未实现）")
        return CreateDatabase(name=name)

    def parse_drop(self):
        token = self.peek()
        if token.kind != "ident":
            raise QueryError(f"found {token.text or 'EOF'}, expected DATABASE/MEASUREMENT")
        word = token.value.upper()
        if word == "DATABASE":
            self.next()
            name = self.expect_ident("database name")
            self._expect_end()
            return DropDatabase(name=name)
        if word == "MEASUREMENT":
            self.next()
            name = self.expect_ident("measurement name")
            self._expect_end()
            return DropMeasurement(name=name)
        raise QueryError(f"DROP {token.value} 未支持（只支持 DROP DATABASE / "
                         f"DROP MEASUREMENT）")

    def parse_delete(self):
        self.expect_word("FROM")
        measurement = self.expect_ident("measurement name")
        where: list[Condition] = []
        if self.match_word("WHERE"):
            where = self.parse_where()
        self._expect_end()
        return DeleteFrom(measurement=measurement, where=where)

    def parse_show(self):
        if self.match_word("DATABASES"):
            self._expect_end()
            return ShowDatabases()
        if self.match_word("MEASUREMENTS"):
            if self.peek_word("WITH"):
                raise QueryError("SHOW MEASUREMENTS WITH MEASUREMENT 未支持")
            limit, offset = self.parse_limit_offset()
            return ShowMeasurements(limit=limit, offset=offset)
        if self.match_word("TAG"):
            if self.match_word("KEYS"):
                measurement = self._optional_from()
                limit, offset = self.parse_limit_offset()
                return ShowTagKeys(measurement=measurement, limit=limit, offset=offset)
            if self.match_word("VALUES"):
                return self.parse_tag_values()
            token = self.peek()
            raise QueryError(f"found {token.text or 'EOF'}, expected KEYS/VALUES")
        if self.match_word("FIELD"):
            self.expect_word("KEYS")
            measurement = self._optional_from()
            limit, offset = self.parse_limit_offset()
            return ShowFieldKeys(measurement=measurement, limit=limit, offset=offset)
        token = self.peek()
        raise QueryError(f"SHOW {token.text or 'EOF'} 未支持（支持 DATABASES/"
                         f"MEASUREMENTS/TAG KEYS/TAG VALUES/FIELD KEYS）")

    def _optional_from(self) -> str | None:
        if self.match_word("FROM"):
            measurement = self.expect_ident("measurement name")
            if self.peek().kind == "punct" and self.peek().value == ".":
                raise QueryError("FROM 中的 db/rp 限定名未支持")
            return measurement
        return None

    def parse_tag_values(self):
        measurement = self._optional_from()
        self.expect_word("WITH")
        self.expect_word("KEY")
        token = self.peek()
        if token.kind == "op" and token.value == "=":
            self.next()
            keys = [self._expect_key_name()]
        elif self.match_word("IN"):
            self.expect_punct("(")
            keys = [self._expect_key_name()]
            while self.peek().kind == "punct" and self.peek().value == ",":
                self.next()
                keys.append(self._expect_key_name())
            self.expect_punct(")")
        else:
            raise QueryError(f"found {token.text or 'EOF'}, expected = or IN"
                             f"（只支持 WITH KEY = \"tag\" / WITH KEY IN (...)）")
        limit, offset = self.parse_limit_offset()
        return ShowTagValues(measurement=measurement, keys=keys,
                             limit=limit, offset=offset)

    def _expect_key_name(self) -> str:
        token = self.peek()
        if token.kind in ("qident", "string", "ident"):
            self.next()
            return token.value
        raise QueryError(f"found {token.text or 'EOF'}, expected tag key")

    # -------------------------------------------------- SELECT

    def parse_select(self):
        items: list[SelectItem] = []
        while True:
            items.append(self.parse_select_item())
            if self.peek().kind == "punct" and self.peek().value == ",":
                self.next()
                continue
            break
        self.expect_word("FROM")
        measurement = self.expect_ident("measurement name")
        if self.peek().kind == "punct" and self.peek().value == ".":
            raise QueryError("FROM 中的 db/rp 限定名未支持")
        if self.peek_word("INTO"):
            raise QueryError("SELECT ... INTO 未支持")
        where: list[Condition] = []
        desc = False
        limit: int | None = None
        offset: int | None = None
        if self.match_word("WHERE"):
            where = self.parse_where()
        if self.peek_word("GROUP"):
            raise QueryError("GROUP BY 未支持（第一版只支持全局聚合与原始点查询，"
                             "GROUP BY time 留待第二版）")
        if self.match_word("ORDER"):
            self.expect_word("BY")
            column = self.expect_ident("ORDER BY 列名")
            if column.lower() != "time":
                raise QueryError(f"ORDER BY 仅支持 time 列，收到 {column!r}")
            if self.match_word("DESC"):
                desc = True
            elif self.match_word("ASC"):
                desc = False
        while not self.at_end():
            if limit is None and self.match_word("LIMIT"):
                limit = self.expect_int("LIMIT 整数")
                continue
            if offset is None and self.match_word("OFFSET"):
                offset = self.expect_int("OFFSET 整数")
                continue
            if self.peek_word("SLIMIT", "SOFFSET", "TZ"):
                token = self.peek()
                raise QueryError(f"{token.value.upper()} 未支持")
            token = self.peek()
            raise QueryError(f"found {token.text or 'EOF'}, expected LIMIT/OFFSET")
        return Select(measurement=measurement, items=items, where=where,
                      desc=desc, limit=limit, offset=offset)

    def parse_select_item(self) -> SelectItem:
        token = self.peek()
        if token.kind == "punct" and token.value == "*":
            self.next()
            return SelectItem(kind="all", name="*")
        if (token.kind == "ident"
                and token.value.lower() in AGGREGATES
                and self.peek(1).kind == "punct" and self.peek(1).value == "("):
            func = self.next().value.lower()
            self.expect_punct("(")
            star = self.peek()
            if star.kind == "punct" and star.value == "*":
                self.next()
                name = "*"
            else:
                name = self.expect_ident("field name")
            self.expect_punct(")")
            alias = self.parse_alias()
            return SelectItem(kind="aggregate", name=name, func=func, alias=alias)
        name = self.expect_ident("field or function")
        if self.peek().kind == "punct" and self.peek().value == "(":
            raise QueryError(f"不支持的函数 {name}()（支持 {'/'.join(AGGREGATES)}）")
        alias = self.parse_alias()
        return SelectItem(kind="field", name=name, alias=alias)

    def parse_alias(self) -> str | None:
        if not self.match_word("AS"):
            return None
        token = self.peek()
        if token.kind in ("ident", "qident", "string"):
            self.next()
            return token.value
        raise QueryError(f"found {token.text or 'EOF'}, expected alias")

    # -------------------------------------------------- WHERE

    def parse_where(self) -> list[Condition]:
        conditions = [self.parse_condition()]
        while self.match_word("AND"):
            conditions.append(self.parse_condition())
        if self.peek_word("OR"):
            raise QueryError("OR 未支持（只支持 AND 连接的条件）")
        return conditions

    def parse_condition(self) -> Condition:
        column = self.expect_ident("condition column")
        token = self.next()
        if token.kind != "op":
            raise QueryError(f"found {token.text or 'EOF'}, expected comparison operator")
        if token.value in ("=~", "!~"):
            raise QueryError("正则匹配（=~ / !~）未支持")
        op = "!=" if token.value == "<>" else token.value
        value = self.parse_literal()
        return Condition(column=column, op=op, value=value)

    def parse_literal(self) -> object:
        token = self.next()
        if token.kind == "regex":
            raise QueryError("正则字面量（/.../）未支持")
        if token.kind == "string":
            return token.value
        if token.kind == "qident":
            return token.value
        if token.kind == "number":
            text = token.value
            if "." in text or "e" in text or "E" in text:
                return float(text)
            return int(text)
        if token.kind == "ident":
            lowered = token.value.lower()
            if lowered == "true":
                return True
            if lowered == "false":
                return False
            if self.peek().kind == "punct" and self.peek().value == "(":
                raise QueryError(f"不支持的函数 {token.value}()（WHERE 只支持字面量）")
            raise QueryError(f"found {token.text}, expected literal "
                             f"(string/number/boolean)")
        raise QueryError(f"found {token.text or 'EOF'}, expected literal")

    def _expect_end(self) -> None:
        if not self.at_end():
            token = self.peek()
            raise QueryError(f"found {token.text}, unexpected trailing token")


# ---------------------------------------------------------------- 入口


def split_statements(text: str) -> list[str]:
    """按引号外的 ``;`` 切多条语句（空语句丢弃）。"""
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if quote:
            if char == "\\" and index + 1 < length:
                buf.append(text[index:index + 2])
                index += 2
                continue
            if char == quote:
                quote = ""
            buf.append(char)
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            buf.append(char)
            index += 1
            continue
        if char == ";":
            parts.append("".join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    parts.append("".join(buf))
    return [part.strip() for part in parts if part.strip()]


def parse_query(text: str) -> list:
    """解析整段 ``q``：返回语句列表；语法错/不支持抛 :class:`QueryError`。"""
    pieces = split_statements(text or "")
    if not pieces:
        raise QueryError("empty query")
    statements = []
    for piece in pieces:
        parser = _Parser(tokenize(piece))
        statement = parser.parse_statement()
        if not parser.at_end():
            token = parser.peek()
            raise QueryError(f"found {token.text}, unexpected trailing token")
        statements.append(statement)
    return statements
