"""``serve`` 的进程级行为：默认只起控制台、自启动服务失败不影响控制台、端口冲突。"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from server.config import loads_jsonc

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def free_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def wait_port(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def port_open(port: int, timeout: float = 0.5) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=timeout).close()
        return True
    except OSError:
        return False


def base_env() -> dict:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # 测试进程里不真的弹浏览器；是否打开由 OpenBrowserTest 单独验证
    env["SQLITEANY_NO_BROWSER"] = "1"
    return env


def write_config(directory: str, services: dict, *, ui_enabled: bool = False,
                 ui_port: int | None = None, log: str = "",
                 active: str = "default") -> str:
    data = {
        "version": 1,
        "server": {"bind": "127.0.0.1", "log": log, "verbose": False},
        "ui": {"enabled": ui_enabled, "port": ui_port or free_port()},
        "activeProject": active,
        "projects": [{
            "id": active,
            "name": "测试项目",
            "data": os.path.join(directory, "data"),
            "services": services,
        }],
    }
    path = os.path.join(directory, "config.jsonc")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("// test\n")
        json.dump(data, fh, ensure_ascii=False, indent=2)
    return path


class ServeBootScopeTest(unittest.TestCase):
    """默认只起控制台；enabled=true 的服务跟着起，起不来也只报警告。"""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="sqliteany_cli_boot_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def start(self, config: str, *extra: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "main.py"), "serve",
             "--config", config, *extra],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=base_env())
        self.addCleanup(self.stop, proc)
        return proc

    @staticmethod
    def stop(proc: subprocess.Popen) -> str:
        if proc.poll() is None:
            proc.terminate()
        try:
            _, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover - 极端情况
            proc.kill()
            _, err = proc.communicate()
        return err or ""

    def test_default_boots_only_console(self):
        redis_port = free_port()
        ui_port = free_port()
        config = write_config(self.dir, {"redis": {"enabled": False, "port": redis_port}},
                              ui_enabled=True, ui_port=ui_port)
        proc = self.start(config)
        self.assertTrue(wait_port(ui_port), "控制台没有起来")
        self.assertFalse(port_open(redis_port), "未开自启动的服务不该被拉起")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "data", "redis.db")))
        self.assertIsNone(proc.poll())

    def test_browser_url_comes_from_config(self):
        """打开的地址是配置里的 ui.port，不是写死的 8080。"""
        ui_port = free_port()
        config = write_config(self.dir, {}, ui_enabled=True, ui_port=ui_port)
        proc = self.start(config)
        self.assertTrue(wait_port(ui_port), "控制台没有起来")
        err = self.stop(proc)
        self.assertIn("已跳过自动打开浏览器", err)
        self.assertIn(f"http://127.0.0.1:{ui_port}/", err)

    def test_autostart_service_boots_beside_console(self):
        redis_port = free_port()
        ui_port = free_port()
        config = write_config(self.dir, {"redis": {"enabled": True, "port": redis_port}},
                              ui_enabled=True, ui_port=ui_port)
        self.start(config)
        self.assertTrue(wait_port(ui_port), "控制台没有起来")
        self.assertTrue(wait_port(redis_port), "自启动的服务没有起来")

    def test_busy_autostart_port_keeps_console_up(self):
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(8)
        self.addCleanup(holder.close)
        busy = holder.getsockname()[1]
        ui_port = free_port()
        config = write_config(self.dir, {"redis": {"enabled": True, "port": busy}},
                              ui_enabled=True, ui_port=ui_port)
        proc = self.start(config)
        self.assertTrue(wait_port(ui_port), "自启动失败不应影响控制台")
        self.assertIsNone(proc.poll(), "控制台不应该退出")
        err = self.stop(proc)
        self.assertIn("default/redis", err)
        self.assertIn("自启动失败", err)
        self.assertIn("控制台不受影响", err)
        # 端口冲突在加载中间件之前就报出来，数据文件不该被创建
        self.assertFalse(os.path.exists(os.path.join(self.dir, "data", "redis.db")))

    def test_busy_console_port_fails_fast(self):
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen(8)
        self.addCleanup(holder.close)
        busy = holder.getsockname()[1]
        redis_port = free_port()
        config = write_config(self.dir, {"redis": {"enabled": True, "port": redis_port}},
                              ui_enabled=True, ui_port=busy)
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "main.py"), "serve",
             "--config", config],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=base_env(), timeout=120)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("端口已被占用", result.stderr)
        self.assertIn("控制台", result.stderr)
        self.assertFalse(port_open(redis_port), "控制台没起来时不该先起其它服务")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "data", "redis.db")))


class ServeHelpTest(unittest.TestCase):
    def test_help_lists_only_config_ui_force(self):
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "main.py"), "serve", "help"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=base_env(), timeout=60)
        self.assertEqual(result.returncode, 0)
        text = result.stdout + result.stderr
        self.assertIn("--config", text)
        self.assertIn("--ui", text)
        self.assertIn("--force", text)
        self.assertNotIn("--redis", text)
        self.assertNotIn("--requirepass", text)


class OpenBrowserTest(unittest.TestCase):
    """浏览器在控制台起来之后打开，地址取配置里的 ui.port，而不是写死的 8080。"""

    def test_opens_url_after_console_starts(self):
        from server import cli

        with mock.patch.object(cli.webbrowser, "open", return_value=True) as opener, \
                mock.patch.dict(cli.os.environ, {}, clear=True):
            cli._open_browser("http://127.0.0.1:9123/")
        opener.assert_called_once_with("http://127.0.0.1:9123/")

    def test_env_guard_skips_browser(self):
        from server import cli

        with mock.patch.object(cli.webbrowser, "open") as opener, \
                mock.patch.dict(cli.os.environ, {"SQLITEANY_NO_BROWSER": "1"}):
            cli._open_browser("http://127.0.0.1:8080/")
        opener.assert_not_called()


class ServeLogTest(unittest.TestCase):
    """日志统一落在 logs/ 下：config.jsonc 的 server.log 控制文件名，空串表示不写。"""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="sqliteany_cli_log_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.port = free_port()
        self.config = write_config(
            self.dir,
            {"redis": {"enabled": True, "port": self.port}},
            log="serve.log")

    def start(self, *extra: str):
        env = base_env()
        env["SQLITEANY_LOG_DIR"] = self.dir
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "main.py"), "serve",
             "--config", self.config, *extra],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        self.addCleanup(self.stop, proc)
        self.assertTrue(wait_port(self.port), "serve 没有按时监听")
        return proc

    @staticmethod
    def stop(proc) -> None:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - 极端情况
            proc.kill()
            proc.wait()

    def test_default_log_file(self):
        self.start()
        path = os.path.join(self.dir, "serve.log")
        self.assertTrue(os.path.exists(path), "serve 没写 serve.log")
        text = Path(path).read_text(encoding="utf-8")
        self.assertIn("[INFO]", text)
        self.assertIn("已监听", text)
        self.assertIn("日志文件:", text)

    def test_custom_log_file(self):
        # 改写配置里的日志文件名
        data = loads_jsonc(Path(self.config).read_text(encoding="utf-8"))
        data["server"]["log"] = "redis-smoke.log"
        with open(self.config, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        proc = self.start()
        self.stop(proc)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "redis-smoke.log")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "serve.log")))

    def test_no_log(self):
        data = loads_jsonc(Path(self.config).read_text(encoding="utf-8"))
        data["server"]["log"] = ""
        with open(self.config, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        proc = self.start()
        self.stop(proc)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "serve.log")))


class ServeUiOnlyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="sqliteany_cli_ui_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_ui_only_and_health(self):
        ui_port = free_port()
        config = write_config(self.dir, {}, ui_enabled=True, ui_port=ui_port)
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "main.py"), "serve",
             "--config", config],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=base_env())
        self.addCleanup(self._stop, proc)
        self.assertTrue(wait_port(ui_port), "控制台没有起来")
        with urllib.request.urlopen(f"http://127.0.0.1:{ui_port}/api/health",
                                    timeout=10) as response:
            body = json.load(response)
        self.assertTrue(body["ok"])
        self.assertEqual(body["data"]["name"], "SQLiteAnything Console")

    def test_ui_override_port(self):
        ui_port = free_port()
        config = write_config(self.dir, {}, ui_enabled=False)
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "main.py"), "serve",
             "--config", config, "--ui", str(ui_port)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=base_env())
        self.addCleanup(self._stop, proc)
        self.assertTrue(wait_port(ui_port), "--ui 覆盖端口没有生效")

    def test_no_services_errors(self):
        config = write_config(self.dir, {}, ui_enabled=False)
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "main.py"), "serve",
             "--config", config],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=base_env(), timeout=60)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("没有要启动的服务", result.stderr)

    def test_invalid_config_fails_cleanly(self):
        config = os.path.join(self.dir, "bad.jsonc")
        with open(config, "w", encoding="utf-8") as fh:
            fh.write("{oops")
        result = subprocess.run(
            [sys.executable, os.path.join(ROOT, "main.py"), "serve",
             "--config", config],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=base_env(), timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("配置文件读取失败", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    @staticmethod
    def _stop(proc) -> None:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
