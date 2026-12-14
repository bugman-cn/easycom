"""Visible keyword and timestamp colors, independent of document text and ANSI formats."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from time import perf_counter

from PySide6.QtCore import QObject, QEvent, QPoint, QTimer
from PySide6.QtGui import QColor, QTextCharFormat, QTextFormat, QTextLayout, QTextCursor

from config.runtime import KEYWORD_SLICE_BUDGET_MS, KEYWORD_FORMAT_CACHE_LIMIT
from core.keyword_matching import KeywordIndex, keyword_pattern
from core.text_matching import utf16_positions

# Only received bodies participate; timestamps, echo and system messages do not.
RX_TEXT_KIND = int(QTextFormat.Property.UserProperty) + 1
RX_PLAIN = 1
RX_ANSI = 2
RX_TIMESTAMP = 3


class KeywordHighlighter(QObject):
    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self._formats = []
        self._colors = ()
        self._index = KeywordIndex(())
        self._timestamp_format = None
        self._padding = 512
        self._rule_key = None
        self._cache = OrderedDict()
        self._format_cache = OrderedDict()
        self._painted = []
        self._append_start = None
        self._task = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._step)
        editor.document().contentsChange.connect(self._changed)
        editor.verticalScrollBar().valueChanged.connect(self.refresh)
        editor.horizontalScrollBar().valueChanged.connect(self.refresh)
        editor.viewport().installEventFilter(self)
        editor.installEventFilter(self)

    def eventFilter(self, obj, event):
        # Qt may deliver destruction events after Python has cleared a wrapper.
        if not hasattr(self, "editor"):
            return False
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.FontChange):
            self.refresh()
        return False

    def set_rules(self, rules):
        active = [rule for rule in rules if rule.get("enabled", True) and rule.get("texts")]
        key = tuple((bool(rule.get("case_sensitive")), bool(rule.get("whole_word")),
                     tuple(filter(None, rule["texts"]))) for rule in active)
        colors = tuple(rule["color"] for rule in active)
        if key == self._rule_key and colors == self._colors:
            return
        if key != self._rule_key:
            self._index = KeywordIndex(key)
            self._padding = 512 + 2 * self._index.max_length
            self._cache.clear()
            self._rule_key = key
        self._colors = colors
        self._formats = []
        for color in colors:
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color))
            self._formats.append(fmt)
        self._format_cache.clear()
        self.refresh()

    @contextmanager
    def append_block(self, cursor):
        # Qt 会把布局失效范围合入 contentsChange，显式记录这次追加的真实起点。
        self._append_start = cursor.position()
        try:
            cursor.beginEditBlock()
            try:
                yield
            finally:
                cursor.endEditBlock()
        finally:
            self._append_start = None

    def _changed(self, position, removed, added):
        # 用户浏览历史时，视口之后的追加无需中断当前的分片着色。
        if self._painted and added > removed and (not removed or self._append_start is not None):
            if self._append_start is not None:
                position = self._append_start
            last = self._painted[-1].block()
            if last.isValid() and position >= last.position() + last.length():
                return
        self.refresh()

    def set_timestamp_format(self, fmt):
        # 新行直接写入当前颜色，历史前缀只在进入视口后覆盖前景色。
        self._timestamp_format = fmt
        self.refresh()

    def refresh(self, *_args):
        self._task = None
        if not self._painted and not self._formats and self._timestamp_format is None:
            return
        if not self._timer.isActive():
            self._timer.start(0)

    def _visible(self):
        viewport = self.editor.viewport()
        first = self.editor.cursorForPosition(QPoint(0, 0)).block()
        last = self.editor.cursorForPosition(QPoint(viewport.width(), viewport.height())).block()
        for _ in range(2):
            if first.previous().isValid():
                first = first.previous()
            if last.next().isValid():
                last = last.next()
        blocks = []
        while first.isValid() and first.position() <= last.position():
            blocks.append(first)
            first = first.next()
        return blocks

    def _paint(self):
        active = self._formats or self._timestamp_format is not None
        blocks = self._visible() if active and self.editor.isVisible() else []
        viewport = self.editor.viewport()
        padding = self._padding
        visible_start = self.editor.cursorForPosition(QPoint(0, 0)).position() - padding
        visible_end = self.editor.cursorForPosition(QPoint(viewport.width(), viewport.height())).position() + padding
        visible_positions = {block.position() for block in blocks}
        for anchor in self._painted:
            old = anchor.block()
            if old.isValid() and old.position() not in visible_positions:
                old.layout().clearFormats()
        # QTextBlock.isValid() can remain true after clear() frees its storage.
        # Cursors track document edits; only resolve their current blocks here.
        self._painted = [QTextCursor(block) for block in blocks]
        for block in blocks:
            revision = block.revision()
            formats = []
            fragments = []
            iterator = block.begin()
            # 时间戳是首片段。与关键词共用一次 setFormats，避免两者互相覆盖。
            if self._timestamp_format is not None and not iterator.atEnd():
                prefix = iterator.fragment()
                fmt = prefix.charFormat()
                if fmt.property(RX_TEXT_KIND) == RX_TIMESTAMP:
                    if fmt.foreground() != self._timestamp_format.foreground():
                        item = QTextLayout.FormatRange()
                        item.start, item.length = 0, prefix.length()
                        item.format = self._timestamp_format
                        formats.append(item)
                    iterator += 1
            while self._formats and not iterator.atEnd():
                fragment = iterator.fragment()
                left = fragment.position()
                if left >= visible_end:
                    break
                right = left + fragment.length()
                iterator += 1
                if right <= visible_start:
                    continue
                kind = fragment.charFormat().property(RX_TEXT_KIND)
                if kind in (RX_PLAIN, RX_ANSI):
                    start, end = max(left, visible_start), min(right, visible_end)
                    if start == left and end == right:
                        text = fragment.text()
                    else:
                        # Keep Qt's UTF-16 slicing for clipped long lines.
                        cursor = QTextCursor(self.editor.document())
                        cursor.setPosition(start)
                        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                        text = cursor.selectedText()
                    fragments.append((start - block.position(), end - start, text, kind))
            key = tuple(fragments)
            cached = self._cache.get(key)
            if cached is None:
                runs = []
                plain = []
                run_end = -1
                for position, length, text, kind in fragments:
                    if kind == RX_PLAIN:
                        plain.append((position, position + length))
                    if run_end != position:
                        runs.append((position, []))
                    runs[-1][1].append(text)
                    run_end = position + length
                matches = []
                for position, parts in runs:
                    text = "".join(parts)
                    convert = utf16_positions(text)
                    for number, (index, literal, case, word) in enumerate(self._index.candidates(text)):
                        if number % 32 == 0:
                            yield
                        if case and literal not in text:
                            continue
                        pattern = keyword_pattern(literal, case, word)
                        for match_number, match in enumerate(pattern.finditer(text)):
                            matches.append((position + convert(match.start()), position + convert(match.end()), index))
                            if match_number % 32 == 31:
                                yield
                matches.sort(key=lambda span: (span[0], -(span[1] - span[0]), span[2]))
                cached = []
                previous_end = -1
                plain_index = 0
                for match_number, (start, end, index) in enumerate(matches):
                    if match_number % 32 == 0:
                        yield
                    if start < previous_end:
                        continue
                    previous_end = end
                    # ANSI retains its format even when a keyword straddles it.
                    # 匹配与文本片段都有序。已经滑过的片段不会被后续匹配覆盖。
                    while plain_index < len(plain) and plain[plain_index][1] <= start:
                        plain_index += 1
                    for i in range(plain_index, len(plain)):
                        lo, hi = plain[i]
                        if lo >= end:
                            break
                        begin, finish = max(lo, start), min(hi, end)
                        if finish > begin:
                            cached.append((begin, finish, index))
                self._cache[key] = cached
                if len(self._cache) > 256:
                    self._cache.popitem(last=False)
            else:
                self._cache.move_to_end(key)
            if not block.isValid() or block.revision() != revision:
                continue
            # Building many Qt ranges must yield too; apply each block atomically.
            for format_number, (start, end, index) in enumerate(cached):
                if format_number % 32 == 0:
                    yield
                format_key = (start, end, index)
                item = self._format_cache.get(format_key)
                if item is None:
                    item = QTextLayout.FormatRange()
                    item.start, item.length = start, end - start
                    item.format = self._formats[index]
                    self._format_cache[format_key] = item
                    if len(self._format_cache) > KEYWORD_FORMAT_CACHE_LIMIT:
                        self._format_cache.popitem(last=False)
                else:
                    self._format_cache.move_to_end(format_key)
                formats.append(item)
            if not block.isValid() or block.revision() != revision:
                continue
            if formats or block.layout().formats():
                block.layout().setFormats(formats)
            yield

    def _step(self):
        if self._task is None:
            self._task = self._paint()
        task = self._task
        deadline = perf_counter() + KEYWORD_SLICE_BUDGET_MS / 1000
        try:
            # Qt layout can synchronously refresh and invalidate this task.
            while self._task is task and perf_counter() < deadline:
                next(task)
        except StopIteration:
            if self._task is task:
                self._task = None
            return
        finally:
            self.editor.viewport().update()
        if self._task is task:
            self._timer.start(1)
