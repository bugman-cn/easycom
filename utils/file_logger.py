"""文件日志：把接收区文本保存到本地文件。"""
from __future__ import annotations

from collections import deque
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Condition, Thread
import time
from typing import TextIO

from config.app_config import get_runtime_root_dir
from config.runtime import FILE_LOG_FLUSH_INTERVAL_S, FILE_LOG_MAX_PENDING_CHARS, TEXT_EXPORT_CHUNK_CHARS


class AsyncLogWriter:
    FLUSH_INTERVAL_S = FILE_LOG_FLUSH_INTERVAL_S
    MAX_PENDING_CHARS = FILE_LOG_MAX_PENDING_CHARS

    def __init__(self, fp: TextIO) -> None:
        self._fp = fp
        self._condition = Condition()
        self._chunks: deque[str] = deque()
        self._pending_chars = 0
        self._closing = False
        self._error = ""
        self._thread = Thread(target=self._run, name="uart-log-writer", daemon=True)
        self._thread.start()

    def write(self, text: str) -> bool:
        if not text:
            return True
        return self._enqueue(text, None)

    def write_many(self, parts: list[str]) -> bool:
        """合并同批文本，容量不足时只接收仍能完整写入的前缀。"""
        if not parts:
            return True
        return self._enqueue("".join(parts), parts)

    def _enqueue(self, text: str, parts: list[str] | None) -> bool:
        with self._condition:
            if self._closing or self._error:
                return False
            if self._pending_chars + len(text) > self.MAX_PENDING_CHARS:
                if parts:
                    for part in parts:
                        if self._pending_chars + len(part) > self.MAX_PENDING_CHARS:
                            break
                        self._chunks.append(part)
                        self._pending_chars += len(part)
                self._error = "自动保存写入队列已满"
                self._condition.notify_all()
                return False
            self._chunks.append(text)
            self._pending_chars += len(text)
            self._condition.notify()
        return True

    def pending_chars(self) -> int:
        with self._condition:
            return self._pending_chars

    def error_message(self) -> str:
        with self._condition:
            return self._error

    def is_finished(self) -> bool:
        return not self._thread.is_alive()

    def request_close(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify_all()

    def close(self, timeout: float = 5.0) -> bool:
        self.request_close()
        self._thread.join(timeout)
        return not self._thread.is_alive() and not self.error_message()

    def _run(self) -> None:
        flush_at = None
        try:
            while True:
                with self._condition:
                    if not self._chunks and not self._closing:
                        wait = None if flush_at is None else max(0.0, flush_at - time.monotonic())
                        self._condition.wait(wait)
                    chunks, self._chunks = self._chunks, deque()
                    chars = self._pending_chars
                    self._pending_chars = 0
                    closing = self._closing
                if chunks:
                    if flush_at is None:
                        flush_at = time.monotonic() + self.FLUSH_INTERVAL_S
                    self._fp.write("".join(chunks))
                if closing or chars >= 64 * 1024 or (flush_at is not None and time.monotonic() >= flush_at):
                    self._fp.flush()
                    flush_at = None
                if closing:
                    self._fp.close()
                    return
        except Exception as exc:
            with self._condition:
                self._error = str(exc)
            try:
                self._fp.close()
            except Exception:
                pass


def ensure_dir(path_text: str) -> Path:
    path = Path(path_text).expanduser()
    if not path.is_absolute():
        path = get_runtime_root_dir() / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def sanitize_filename_part(text: str) -> str:
    bad = '<>:"/\\|?*'
    s = (text or "").strip()
    for ch in bad:
        s = s.replace(ch, "_")
    return s


def log_filename(port: str, note: str) -> str:
    """手动导出和自动日志沿用同一命名规则。"""
    port_part = sanitize_filename_part(port) or "COM"
    note_part = sanitize_filename_part(note)
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    return f"{port_part}_{note_part}_{ts}.txt" if note_part else f"{port_part}_{ts}.txt"


def open_auto_log_file(save_dir: str, port: str, note: str) -> tuple[Path, AsyncLogWriter]:
    path = ensure_dir(save_dir) / log_filename(port, note)
    fp = path.open("a", encoding="utf-8", newline="")
    return path, AsyncLogWriter(fp)


def write_export(path: str, raw: str) -> None:
    """分块还原 Qt 纯文本并写入，完整写入后才替换目标文件。"""
    destination = Path(path).resolve()
    target = NamedTemporaryFile("w", encoding="utf-8", dir=destination.parent, suffix=".tmp", delete=False)
    temporary = Path(target.name)
    try:
        with target:
            for start in range(0, len(raw), TEXT_EXPORT_CHUNK_CHARS):
                # 复原 toPlainText 的段落、换行和空格，文本模式沿用原来的系统换行规则。
                part = raw[start:start + TEXT_EXPORT_CHUNK_CHARS]
                part = part.replace("\u2029", "\n").replace("\u2028", "\n").replace("\xa0", " ")
                target.write(part.replace("\ufdd0", "\n").replace("\ufdd1", "\n"))
        temporary.replace(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
