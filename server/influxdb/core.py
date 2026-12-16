"""InfluxDB 兼容中间件：HTTP 连接循环（复用 S3 的 HTTP 帧层）。

与 Nacos/S3 一样，accept / 线程 / 关停交给 :class:`server.daemon.Server`；这里只做：

- :class:`InfluxDBMiddleware`：配置、SQLite 路径（``data/influxdb.db``）、建表探活；
- :class:`InfluxDBHandler`：每条 HTTP 连接一个 :class:`InfluxEngine`（线程私有
  SQLite 连接），读请求 → :func:`server.influxdb.api.dispatch` → 写响应。

配置键：``data_dir`` / ``path`` / ``port`` / ``bind`` / ``max_body`` / ``verbose``。
"""
from __future__ import annotations

import os
import threading
import traceback

from ..daemon import Handler, Middleware
from ..log import log
from ..s3 import http as httpkit
from . import api
from .engine import InfluxEngine

#: 单个请求体上限（InfluxDB 默认无 body 限制；与 S3 一致取 64 MiB）
MAX_BODY_BYTES = 64 * 1024 * 1024


def _config_int(config: dict, key: str, default: int) -> int:
    value = config.get(key)
    if value is None or value == "":
        return int(default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _default_data_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "data")


class InfluxDBMiddleware(Middleware):
    """一个 InfluxDB 端口一个实例：一个 SQLite 文件、每个连接一个引擎。"""

    name = "influxdb"
    default_port = 8086

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        data_dir = config.get("data_dir") or _default_data_dir()
        self.path = config.get("path") or os.path.join(data_dir, "influxdb.db")
        self.port = _config_int(config, "port", 0)
        self.bind = config.get("bind") or "127.0.0.1"
        self.max_body = _config_int(config, "max_body", MAX_BODY_BYTES)
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        self._handlers: set[InfluxDBHandler] = set()
        self.accepted = 0
        self.connections = 0
        self.writes = 0
        self.queries = 0
        # 探活：建表/补表，顺便确认数据文件可写（失败直接抛给 supervisor）
        probe = InfluxEngine(self.path)
        probe.close()

    # ------------------------------------------------------------ 连接

    def create_handler(self, sock, addr) -> "InfluxDBHandler":
        engine = InfluxEngine(self.path, create=False)
        try:
            handler = InfluxDBHandler(self, sock, addr, engine)
        except BaseException:
            try:
                engine.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        with self._lock:
            self._handlers.add(handler)
            self.accepted += 1
            self.connections += 1
        return handler

    def handler_closed(self, handler: "InfluxDBHandler") -> None:
        with self._lock:
            if handler in self._handlers:
                self._handlers.discard(handler)
                self.connections -= 1

    def close(self) -> None:
        """关停：关闭所有在途连接。"""
        self.stopping.set()
        with self._lock:
            handlers = list(self._handlers)
        for handler in handlers:
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass


class InfluxDBHandler(Handler):
    """一条 InfluxDB HTTP 连接（keep-alive 上可承载多个请求）。"""

    def __init__(self, middleware: InfluxDBMiddleware, sock, addr,
                 engine: InfluxEngine) -> None:
        super().__init__(sock, addr)
        self.mw = middleware
        self.engine = engine
        self.http = httpkit.HttpConnection(sock, max_body=middleware.max_body)
        self._engine_closed = False
        self._engine_lock = threading.Lock()
        self._owner_thread = threading.get_ident()
        self.handled = 0

    def execute(self, argv):  # pragma: no cover - InfluxDB 不走 RESP
        raise NotImplementedError("InfluxDB 连接不走 RESP 命令接口")

    def serve_loop(self) -> None:
        try:
            while not self.closed and not self.mw.stopping.is_set():
                try:
                    request = self.http.read_request()
                except httpkit.HttpError as exc:
                    self._write_frame_error(exc)
                    break
                if request is None:
                    break
                self.mw.requests += 1
                try:
                    response = api.dispatch(self.engine, self.mw, request)
                except BaseException as exc:  # noqa: BLE001 - 统一转 Influx 错误体
                    log("ERROR", f"[influxdb] 请求异常 {request.path}: "
                                 f"{traceback.format_exc()}")
                    response = api.error_response(exc, status=getattr(exc, "status", 500))
                self.handled += 1
                if self.mw.verbose:
                    log("INFO", f"[influxdb] {request.method} {request.path} "
                                f"-> {response.status}")
                self.http.write_response(response)
                if not request.keep_alive:
                    break
        except (ConnectionError, OSError):
            pass
        finally:
            self.closed = True
            self._close_engine()
            self.http.close()
            self.mw.handler_closed(self)

    def _write_frame_error(self, exc: httpkit.HttpError) -> None:
        status = exc.status if 400 <= exc.status <= 599 else 400
        level = "WARN" if status in (413, 431) else "INFO"
        log(level, f"[influxdb] 协议错误 {self.addr}: {exc.reason}")
        self.http.write_response(api.error_response(exc, status=status))

    # ------------------------------------------------------------ 生命周期

    def _close_engine(self) -> None:
        with self._engine_lock:
            if self._engine_closed:
                return
            self._engine_closed = True
        try:
            self.engine.close()
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        self.closed = True
        try:
            super().close()
        except Exception:  # noqa: BLE001
            pass
        if threading.get_ident() == self._owner_thread:
            self._close_engine()
