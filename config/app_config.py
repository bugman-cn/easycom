"""应用配置管理：JSON 文件读写，单例模式。

开发运行默认写入项目根目录 auto-gen/；打包运行写入 exe 同级目录下的 auto-gen/。
"""
from __future__ import annotations

import json
import logging
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

from config.defaults import (
    DEFAULTS, DEFAULT_TS_FORMAT, RX_COLOR_DEFAULT_COLORS, RX_COLOR_DEFAULT_GROUP_COUNT,
)
from config.runtime import RX_COLOR_MAX_GROUPS
from config.shared_data import SharedDataWatcher, SharedJson, atomic_write_json, json_lock
from utils import diagnostics

# 配置目录与主配置文件
def get_runtime_root_dir() -> Path:
    # 打包后以 exe 所在目录作为运行根目录；移动 exe 即形成全新运行环境。
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _resolve_config_dir() -> Path:
    return get_runtime_root_dir() / "auto-gen"


_CONFIG_DIR = _resolve_config_dir()
_APP_CONFIG = _CONFIG_DIR / "app.json"


def _normalize_ts_format(value: str) -> str:
    s = (value or "").strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1].strip()
    key = s.lower()
    alias = {
        "yyyy-mm-dd hh:mm:ss.xxx": "yyyy-MM-dd hh:mm:ss.xxx",
        "yyyy-mm-dd hh:mm:ss.sss": "yyyy-MM-dd hh:mm:ss.xxx",
        "yy-mm-dd hh:mm:ss.xxx": "yy-MM-dd hh:mm:ss.xxx",
        "yy-mm-dd hh:mm:ss.sss": "yy-MM-dd hh:mm:ss.xxx",
        "mm-dd hh:mm:ss.xxx": "MM-dd hh:mm:ss.xxx",
        "mm-dd hh:mm:ss.sss": "MM-dd hh:mm:ss.xxx",
        "hh:mm:ss.xxx": "hh:mm:ss.xxx",
        "hh:mm:ss.sss": "hh:mm:ss.xxx",
        "hh:mm:ss": "hh:mm:ss",
    }
    return alias.get(key, DEFAULT_TS_FORMAT)


def get_config_dir() -> Path:
    return _CONFIG_DIR

class AppConfig:
    """应用配置单例，封装 JSON 读写。"""

    def __init__(self) -> None:
        self._data: dict[str, Any] = dict(DEFAULTS)
        self._pending: dict[str, Any] = {}
        self._load()

    # ---------- 通用接口 ----------
    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._save({key: value})

    # ---------- 便捷属性 ----------
    @property
    def theme(self) -> str:
        return str(self.get("theme", DEFAULTS["theme"]))

    @theme.setter
    def theme(self, value: str) -> None:
        self.set("theme", value)

    @property
    def font_size(self) -> int:
        return int(self.get("font_size", DEFAULTS["font_size"]))

    @font_size.setter
    def font_size(self, value: int) -> None:
        self.set("font_size", value)

    @property
    def ts_color_dark(self) -> str:
        return str(self.get("ts_color_dark", DEFAULTS["ts_color_dark"]))

    @ts_color_dark.setter
    def ts_color_dark(self, value: str) -> None:
        self.set("ts_color_dark", value)

    @property
    def ts_color_light(self) -> str:
        return str(self.get("ts_color_light", DEFAULTS["ts_color_light"]))

    @ts_color_light.setter
    def ts_color_light(self, value: str) -> None:
        self.set("ts_color_light", value)

    @property
    def search_color_dark(self) -> str:
        return str(self.get("search_color_dark", DEFAULTS["search_color_dark"]))

    @search_color_dark.setter
    def search_color_dark(self, value: str) -> None:
        self.set("search_color_dark", value)

    @property
    def search_color_light(self) -> str:
        return str(self.get("search_color_light", DEFAULTS["search_color_light"]))

    @search_color_light.setter
    def search_color_light(self, value: str) -> None:
        self.set("search_color_light", value)

    @property
    def search_opacity(self) -> int:
        return int(self.get("search_opacity", DEFAULTS["search_opacity"]))

    @search_opacity.setter
    def search_opacity(self, value: int) -> None:
        self.set("search_opacity", max(0, min(255, int(value))))

    @property
    def buffer_size_mb(self) -> int:
        return int(self.get("buffer_size_mb", DEFAULTS["buffer_size_mb"]))

    @buffer_size_mb.setter
    def buffer_size_mb(self, value: int) -> None:
        self.set("buffer_size_mb", value)

    @property
    def encoding(self) -> str:
        return str(self.get("encoding", DEFAULTS["encoding"]))

    @encoding.setter
    def encoding(self, value: str) -> None:
        self.set("encoding", value)

    @property
    def tx_encoding(self) -> str:
        return str(self.get("tx_encoding", DEFAULTS["tx_encoding"]))

    @tx_encoding.setter
    def tx_encoding(self, value: str) -> None:
        self.set("tx_encoding", value)

    @property
    def ts_enabled(self) -> bool:
        return bool(self.get("ts_enabled", DEFAULTS["ts_enabled"]))

    @ts_enabled.setter
    def ts_enabled(self, value: bool) -> None:
        self.set("ts_enabled", value)

    @property
    def ts_format(self) -> str:
        return _normalize_ts_format(str(self.get("ts_format", DEFAULT_TS_FORMAT)))

    @ts_format.setter
    def ts_format(self, value: str) -> None:
        self.set("ts_format", _normalize_ts_format(str(value)))

    @property
    def send_crlf(self) -> bool:
        return bool(self.get("send_crlf", DEFAULTS["send_crlf"]))

    @send_crlf.setter
    def send_crlf(self, value: bool) -> None:
        self.set("send_crlf", value)

    @property
    def send_hex(self) -> bool:
        return bool(self.get("send_hex", DEFAULTS["send_hex"]))

    @send_hex.setter
    def send_hex(self, value: bool) -> None:
        self.set("send_hex", value)

    @property
    def tx_echo_enabled(self) -> bool:
        return bool(self.get("tx_echo_enabled", DEFAULTS["tx_echo_enabled"]))

    @tx_echo_enabled.setter
    def tx_echo_enabled(self, value: bool) -> None:
        self.set("tx_echo_enabled", value)

    @property
    def auto_reconnect(self) -> bool:
        return bool(self.get("auto_reconnect", DEFAULTS["auto_reconnect"]))

    @auto_reconnect.setter
    def auto_reconnect(self, value: bool) -> None:
        self.set("auto_reconnect", value)

    @property
    def tx_line_ending(self) -> str:
        return str(self.get("tx_line_ending", DEFAULTS["tx_line_ending"]))

    @tx_line_ending.setter
    def tx_line_ending(self, value: str) -> None:
        self.set("tx_line_ending", value)

    @property
    def auto_save_enabled(self) -> bool:
        return bool(self.get("auto_save_enabled", DEFAULTS["auto_save_enabled"]))

    @auto_save_enabled.setter
    def auto_save_enabled(self, value: bool) -> None:
        self.set("auto_save_enabled", value)

    @property
    def auto_save_dir(self) -> str:
        return str(self.get("auto_save_dir", DEFAULTS["auto_save_dir"]))

    @auto_save_dir.setter
    def auto_save_dir(self, value: str) -> None:
        saved = str(value).strip() or str(DEFAULTS["auto_save_dir"])
        self.set("auto_save_dir", saved)

    @property
    def keep_awake(self) -> bool:
        return bool(self.get("keep_awake", DEFAULTS["keep_awake"]))

    @keep_awake.setter
    def keep_awake(self, value: bool) -> None:
        self.set("keep_awake", value)

    @property
    def window_width(self) -> int:
        return int(self.get("window_width", DEFAULTS["window_width"]))

    @property
    def window_height(self) -> int:
        return int(self.get("window_height", DEFAULTS["window_height"]))

    @property
    def window_maximized(self) -> bool:
        return bool(self.get("window_maximized", DEFAULTS["window_maximized"]))

    @property
    def scroll_mode(self) -> str:
        return str(self.get("scroll_mode", DEFAULTS["scroll_mode"]))

    @scroll_mode.setter
    def scroll_mode(self, value: str) -> None:
        self.set("scroll_mode", value)

    @property
    def serial_mode(self) -> str:
        return str(self.get("serial_mode", DEFAULTS["serial_mode"]))

    @serial_mode.setter
    def serial_mode(self, value: str) -> None:
        self.set("serial_mode", value)

    def save_window_size(self, width: int, height: int) -> None:
        """保存窗口尺寸（像素）。"""
        self._save({"window_width": max(320, int(width)), "window_height": max(240, int(height))})

    def save_window_state(self, width: int, height: int, maximized: bool) -> None:
        """保存窗口尺寸与最大化状态。"""
        self._save({
            "window_width": max(320, int(width)), "window_height": max(240, int(height)),
            "window_maximized": bool(maximized),
        })

    def save_window_maximized(self, maximized: bool) -> None:
        """仅保存最大化状态，不改动已保存的窗口尺寸。"""
        self.set("window_maximized", bool(maximized))

    # ---------- 持久化 ----------
    @staticmethod
    def _read() -> dict:
        try:
            data = json.loads(_APP_CONFIG.read_bytes())
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}

    def _load(self) -> None:
        try:
            with json_lock(_APP_CONFIG):
                loaded = self._read()
                self._data.update(loaded)
                self._data["ts_format"] = self.ts_format
                if loaded != self._data:
                    atomic_write_json(_APP_CONFIG, self._data)
        except OSError:
            # 只读目录或锁暂时不可用时，仍尽量恢复已有偏好。
            try:
                self._data.update(self._read())
            except OSError:
                pass
            diagnostics.event(logging.WARNING, "加载应用设置失败", key="app.load")

    def _save(self, changes: dict) -> None:
        # 只提交本窗口真正改动的键。其他窗口的偏好仅用于下次启动。
        self._pending.update({k: v for k, v in changes.items() if self._data.get(k) != v})
        self._data.update(changes)
        if not self._pending:
            return
        try:
            with json_lock(_APP_CONFIG):
                latest = self._read()
                atomic_write_json(_APP_CONFIG, {**DEFAULTS, **latest, **self._pending})
            self._pending.clear()
        except OSError:
            diagnostics.event(logging.WARNING, "保存应用设置失败", key="app.save")


# ---------- UART 端口配置历史 ----------------
# 独立持久化：<config_dir>/uart-history/history.json

_MAX_UART_CONFIG = 64

def _com_sort_key(port: str) -> int:
    """从 'COM60' 提取数字 60 用于排序；非 COM 格式回退到 0。"""
    import re
    m = re.search(r"\d+", port)
    return int(m.group()) if m else 0


class _History(SharedJson):
    _saved_mtime: int | None = None

    def _save(self, change) -> bool:
        """change 只返回新列表或字典。写失败时保留本窗口的记录，不打断串口操作。"""
        try:
            with json_lock(self.path):
                latest = self._read()
                updated = change(latest)
                modified = updated != latest
                if modified:
                    atomic_write_json(self.path, updated)
                self._saved_mtime = self.path.stat().st_mtime_ns if updated else None
        except (OSError, ValueError, TypeError):
            self._saved_mtime = None
            diagnostics.event(logging.WARNING, f"保存历史失败: {self.path}", key=str(self.path))
            updated = change(self._data)
            modified = updated != self._data
        self._replace(updated)
        return modified


class UartHistory(_History):
    """串口配置历史。只更新指定端口的已修改字段。"""

    def __init__(self) -> None:
        super().__init__(_CONFIG_DIR / "uart-history" / "history.json", dict, self._normalize_ports)

    @staticmethod
    def _normalize_ports(data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("串口历史必须是对象")
        return {key: data[key] for key in sorted(data, key=_com_sort_key) if isinstance(data[key], dict)}

    def get(self, port: str) -> dict | None:
        return self._data.get(port)

    def save(self, port: str, cfg: dict) -> None:
        def update(ports: dict) -> dict:
            result = ports.copy()
            result[port] = {**result.pop(port, {}), **cfg}
            while len(result) > _MAX_UART_CONFIG:
                del result[next(iter(result))]
            return self._normalize_ports(result)

        self._save(update)

    def note(self, port: str) -> str:
        value = self._data.get(port, {}).get("note", "")
        return value if isinstance(value, str) else ""

    def save_note(self, port: str, note: str) -> None:
        self.save(port, {"note": note})


_SEARCH_HISTORY_MAX = 32


class SearchHistory(_History):
    """检索历史，普通和终端模式共用。"""

    def __init__(self) -> None:
        super().__init__(_CONFIG_DIR / "search-history" / "history.json", list, self._clean)

    @staticmethod
    def _clean(items: list) -> list[str]:
        if not isinstance(items, list):
            raise ValueError("检索历史必须是列表")
        texts = (str(item).strip() for item in items)
        return list(dict.fromkeys(s for s in texts if s))[:_SEARCH_HISTORY_MAX]

    @property
    def items(self) -> list[str]:
        return list(self._data)

    def load_into(self, target: list[str]) -> None:
        target[:] = self._data

    def add(self, text: str, *, require_existing: bool = False) -> None:
        text = text.strip()
        if not text:
            return

        def update(latest: list[str]) -> list[str]:
            # 自动保存与清空操作可能先于目录通知发生，在锁内确认旧词仍然存在。
            if require_existing and text not in latest:
                return latest
            return self._clean([text, *latest])

        self._save(update)

    def clear(self) -> None:
        self._save(lambda _: [])

    def save(self, items: list[str]) -> None:
        """显式替换整个列表。单项操作使用 add 和 clear。"""
        self._save(lambda _: self._clean(items))


_TX_HISTORY_MAX = 99


class TxHistory(_History):
    """发送历史，按 text、hex 和 crlf 联合去重。"""

    def __init__(self) -> None:
        super().__init__(_CONFIG_DIR / "tx-history" / "history.json", list, self._clean)

    @property
    def items(self) -> list[dict]:
        return list(self._data)

    @staticmethod
    def _clean(items: list) -> list[dict]:
        if not isinstance(items, list):
            raise ValueError("发送历史必须是列表")
        seen = set()
        cleaned = []
        for item in items:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text", ""))
            key = text, bool(item.get("hex")), bool(item.get("crlf"))
            if text and key not in seen:
                seen.add(key)
                cleaned.append({"text": text, "hex": key[1], "crlf": key[2]})
                if len(cleaned) == _TX_HISTORY_MAX:
                    break
        return cleaned

    def add(self, text: str, hex_enabled: bool, crlf_enabled: bool) -> None:
        entry = {"text": str(text), "hex": bool(hex_enabled), "crlf": bool(crlf_enabled)}
        if not entry["text"]:
            return
        # 定时重复发送跳过读写。若别的窗口刚清空历史，通知到达前也能重新记录。
        if self._data and self._data[0] == entry and self._saved_mtime is not None:
            try:
                if self.path.stat().st_mtime_ns == self._saved_mtime:
                    return
            except OSError:
                pass
        self._save(lambda latest: ([entry] + [it for it in latest if it != entry])[:_TX_HISTORY_MAX])

    def clear(self) -> None:
        self._save(lambda _: [])

    def remove(self, entry: dict) -> bool:
        return self._save(lambda latest: [it for it in latest if it != entry])


# ---------- 接收文本颜色高亮 --------------------------
# 独立持久化：<config_dir>/color-text/color_text.json

class RxColorHighlight(SharedJson):
    """接收区文本颜色过滤，独立 JSON 文件读写。"""

    def __init__(self) -> None:
        super().__init__(_CONFIG_DIR / "color-text" / "color_text.json", self._defaults, self._normalize_groups)

    @classmethod
    def _defaults(cls) -> list[dict]:
        return [cls.default_group(i) for i in range(RX_COLOR_DEFAULT_GROUP_COUNT)]

    @classmethod
    def _normalize_groups(cls, loaded: list) -> list[dict]:
        if not isinstance(loaded, list) or not loaded:
            raise ValueError("关键词分组必须是非空列表")
        # 外部配置超出上限时保留全部；仅补缺失字段，已有文本与选项保持原样。
        normalized = cls._clean_groups(loaded)
        return [{**defaults, **group} for defaults, group in zip(normalized, loaded)]

    @property
    def items(self) -> list[dict]:
        """返回独立副本，编辑草稿不会修改已保存的颜色和关键词。"""
        return deepcopy(self._data)

    @staticmethod
    def default_group(index: int) -> dict:
        """创建一组独立的默认设置，颜色按色板循环。"""
        return {
            "color": RX_COLOR_DEFAULT_COLORS[index % len(RX_COLOR_DEFAULT_COLORS)],
            "texts": [],
            "case_sensitive": False,
            "whole_word": False,
            "enabled": False,
        }

    @classmethod
    def _clean_groups(cls, groups: list[dict]) -> list[dict]:
        cleaned: list[dict] = []
        for index, group in enumerate(groups):
            if not isinstance(group, dict):
                raise ValueError("关键词分组必须是对象")
            color = str(group.get("color", "")).strip()
            raw_texts = group.get("texts", [])
            if isinstance(raw_texts, str):
                raw_texts = raw_texts.splitlines()
            if not isinstance(raw_texts, list):
                raise ValueError("关键词必须是列表或多行文本")
            texts = [text.strip() for text in raw_texts if isinstance(text, str) and text.strip()]
            cleaned.append({
                "color": color or cls.default_group(index)["color"],
                "texts": texts,
                "case_sensitive": bool(group.get("case_sensitive", False)),
                "whole_word": bool(group.get("whole_word", False)),
                "enabled": bool(group.get("enabled", bool(texts))),
            })
        return cleaned

    def save(self, groups: list[dict], *, expected: list[dict] | None = None) -> bool:
        """保存实际数量的颜色组；拒绝越界输入，避免静默截断已有数据。"""
        if not isinstance(groups, list) or not 1 <= len(groups) <= RX_COLOR_MAX_GROUPS:
            raise ValueError(f"关键词分组数量必须为 1～{RX_COLOR_MAX_GROUPS} 组")
        cleaned = self._clean_groups(groups)
        # 在同一把锁内检查编辑起点，防止打开对话框后覆盖其他窗口的修改。
        with json_lock(self.path):
            latest = self._read()
            conflict = expected is not None and latest != expected and latest != cleaned
            if not conflict and latest != cleaned:
                atomic_write_json(self.path, cleaned)
        self._replace(latest if conflict else cleaned)
        return not conflict


# 全局单例
config = AppConfig()
uart_history = UartHistory()
search_history = SearchHistory()
tx_history = TxHistory()
rx_color_hilight = RxColorHighlight()


def watch_shared_data(parent, refresh_commands) -> SharedDataWatcher:
    stores = (uart_history, search_history, tx_history, rx_color_hilight)
    callbacks = {store.path.parent: store.reload for store in stores}
    callbacks[_CONFIG_DIR / "cmd"] = refresh_commands
    return SharedDataWatcher(parent, callbacks)
