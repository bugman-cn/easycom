"""同一运行目录下的 JSON 写入和多实例变更通知。"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from PySide6.QtCore import QFileSystemWatcher, QIODevice, QLockFile, QObject, QSaveFile, QTimer, Signal

from utils import diagnostics


@contextmanager
def json_lock(path: Path) -> Iterator[None]:
    """锁住整个读、改、写过程。短暂竞争时避免 QLockFile 默认的长退避。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(path) + ".lock")
    deadline = time.monotonic() + 0.25
    while not lock.tryLock(0):
        if lock.error() != QLockFile.LockError.LockFailedError or time.monotonic() >= deadline:
            raise OSError(f"无法锁定 {path.name} ({lock.error().name})")
        time.sleep(0.004)
    try:
        yield
    finally:
        lock.unlock()


def atomic_write_json(path: Path, data: Any) -> None:
    """同目录原子替换，读者只能看到完整的旧版或新版。"""
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    for attempt in range(3):
        target = QSaveFile(str(path))
        if not target.open(QIODevice.OpenModeFlag.WriteOnly) or target.write(payload) != len(payload):
            raise OSError(target.errorString())
        if target.commit():
            return
        # Windows 下其他进程短暂打开旧文件时可能无法替换。
        if attempt == 2:
            raise OSError(target.errorString())
        time.sleep(0.005)


class SharedJson(QObject):
    """保留进程内快照。写入基于锁内读到的最新内容，释放锁后再通知界面。"""

    changed = Signal()

    def __init__(self, path: Path, default: Callable, normalize: Callable) -> None:
        super().__init__()
        self.path = path
        self._default = default
        self._normalize = normalize
        self._data = default()
        self.reload()

    def _read(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return self._default()
        return self._normalize(json.loads(raw))

    def _replace(self, data) -> None:
        if self._data != data:
            self._data = data
            self.changed.emit()

    def reload(self) -> bool:
        try:
            self._replace(self._read())
            return True
        except (OSError, ValueError, TypeError):
            # 文件暂时不可读或格式不对时保留有效快照。
            diagnostics.event(logging.WARNING, f"读取共享数据失败: {self.path}", key=str(self.path))
            return False


class SharedDataWatcher(QObject):
    """监听目录以覆盖文件首次创建和原子替换。合并突发事件并定期补查漏报。"""

    def __init__(self, parent: QObject, callbacks: dict[Path, Callable[[], bool | None]]) -> None:
        super().__init__(parent)
        self._callbacks = callbacks
        self._versions = {}
        self._dirty: set[Path] = set()
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._schedule)
        self._pending = QTimer(self, singleShot=True, interval=15)
        self._pending.timeout.connect(self._check)
        self._fallback = QTimer(self, interval=1000)
        self._fallback.timeout.connect(self._check)
        self._fallback.start()
        self._check()

    def stop(self) -> None:
        self._fallback.stop()
        self._pending.stop()
        self._watcher.blockSignals(True)
        if paths := self._watcher.directories():
            self._watcher.removePaths(paths)

    def _schedule(self, name: str) -> None:
        self._dirty.add(Path(name))
        if not self._pending.isActive():
            self._pending.start()

    def _check(self) -> None:
        dirty, self._dirty = self._dirty, set()
        watched = {Path(name) for name in self._watcher.directories()}
        for directory, refresh in self._callbacks.items():
            try:
                # 尚未保存过的历史目录可能不存在，先监听其父目录。
                target = directory if directory.is_dir() else directory.parent
                if target not in watched and self._watcher.addPath(str(target)):
                    watched.add(target)
                with os.scandir(directory) as entries:
                    version = {e.name: (e.stat().st_mtime_ns, e.stat().st_size)
                               for e in entries if e.name.endswith(".json")}
            except FileNotFoundError:
                version = {}
            except OSError:
                continue
            # 部分文件系统的修改时间精度不足，收到目录通知时仍要读最新内容。
            if directory in dirty or self._versions.get(directory) != version:
                if refresh() is False:
                    self._versions.pop(directory, None)
                else:
                    self._versions[directory] = version
