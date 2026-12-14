"""数据转换与格式化纯函数：bytes<->hex、时间戳、换行。"""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache


def bytes_to_hex(data: bytes) -> str:
    """bytes -> 'AA BB CC' 大写空格分隔。"""
    return data.hex(" ").upper()


def hex_string_to_bytes(s: str) -> bytes:
    """'41 42 43' 或 '414243' -> bytes。

    容错：去掉所有空白与常见分隔符，按2位分组；奇数位补0；
    非法十六进制字符触发 ValueError。
    """
    cleaned = "".join(ch for ch in s if ch not in " \t\r\n,;-_")
    if len(cleaned) % 2:
        cleaned = "0" + cleaned
    try:
        return bytes.fromhex(cleaned)
    except ValueError as e:
        raise ValueError(f"HEX 字符串非法: {e}") from e


@lru_cache(maxsize=16)
def _timestamp_pattern(style: str) -> str:
    style_key = (style or "").strip()
    if style_key.startswith("[") and style_key.endswith("]"):
        style_key = style_key[1:-1].strip()
    key = style_key.lower().replace(".sss", ".xxx")
    return {
        "yy-mm-dd hh:mm:ss.xxx": "%y-%m-%d %H:%M:%S.",
        "mm-dd hh:mm:ss.xxx": "%m-%d %H:%M:%S.",
        "hh:mm:ss.xxx": "%H:%M:%S.",
        "hh:mm:ss": "%H:%M:%S",
    }.get(key, "%Y-%m-%d %H:%M:%S.")


def format_timestamp(ts_seconds: float | None = None, style: str = "yyyy-MM-dd hh:mm:ss.xxx") -> str:
    """时间戳，精度到毫秒。"""
    now = datetime.fromtimestamp(ts_seconds) if ts_seconds is not None else datetime.now()
    fmt = _timestamp_pattern(style)
    return now.strftime(fmt) + (f"{now.microsecond // 1000:03d}" if fmt.endswith(".") else "")


@lru_cache(maxsize=8)
def _second_prefix(seconds: int, fmt: str) -> str:
    return datetime.fromtimestamp(seconds).strftime(fmt)


def format_timestamp_ms(milliseconds: int, style: str) -> str:
    """高频接收行复用同一秒的日期和时间，只拼接变化的毫秒。"""
    seconds, millis = divmod(milliseconds, 1000)
    fmt = _timestamp_pattern(style)
    prefix = _second_prefix(seconds, fmt)
    return f"{prefix}{millis:03d}" if fmt.endswith(".") else prefix


def append_crlf(text: str, line_ending: str = "\r\n") -> str:
    """追加指定的换行符。"""
    return text + line_ending


def bytes_to_ascii(data: bytes, encoding: str = "utf-8") -> str:
    """bytes -> 文本，解码失败用替换字符避免崩溃。"""
    return data.decode(encoding, errors="replace")
