"""按接收编码统计选区字节数，大选区在事件循环中分片读取。"""
from __future__ import annotations

import codecs
from collections.abc import Callable
from time import perf_counter

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QPlainTextEdit, QTextEdit

from config.runtime import SELECTION_CHUNK_CHARS, SELECTION_SLICE_BUDGET_MS


class SelectionCounter(QObject):
    def __init__(self, editor: QPlainTextEdit | QTextEdit, encoding: Callable[[], str],
                 newline: str, display: Callable[[int | None], None]) -> None:
        super().__init__(editor)
        self._editor = editor
        self._encoding = encoding
        self._newline = newline
        self._display = display
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._step)
        self._end = 0
        editor.selectionChanged.connect(self.refresh)
        editor.document().contentsChange.connect(self._changed)

    def _changed(self, position: int, removed: int, added: int) -> None:
        # 末尾持续追加不打断前面选区的计数。
        if position < self._end and (removed or added):
            self.refresh()

    def refresh(self) -> None:
        cursor = self._editor.textCursor()
        self._timer.stop()
        self._end = cursor.selectionEnd() if cursor.hasSelection() else 0
        if not self._end:
            self._display(None)
            return
        self._pos = cursor.selectionStart()
        if self._end - self._pos <= SELECTION_CHUNK_CHARS:
            text = cursor.selectedText().replace("\u2029", self._newline)
            self._display(len(text.encode(self._encoding(), errors="replace")))
            return
        self._encoder = codecs.getincrementalencoder(self._encoding())(errors="replace")
        self._count = 0
        self._timer.start(0)

    def _step(self) -> None:
        deadline = perf_counter() + SELECTION_SLICE_BUDGET_MS / 1000
        doc = self._editor.document()
        cursor = QTextCursor(doc)
        while self._pos < self._end:
            stop = min(self._end, self._pos + SELECTION_CHUNK_CHARS)
            # QTextCursor 使用 UTF-16 位置，分片不能切开代理对。
            if stop < self._end and 0xDC00 <= ord(doc.characterAt(stop)) <= 0xDFFF:
                stop -= 1
            cursor.setPosition(self._pos)
            cursor.setPosition(stop, QTextCursor.MoveMode.KeepAnchor)
            text = cursor.selectedText().replace("\u2029", self._newline)
            self._count += len(self._encoder.encode(text, final=stop == self._end))
            self._pos = stop
            if stop < self._end and perf_counter() >= deadline:
                self._timer.start(1)
                return
        self._display(self._count)
