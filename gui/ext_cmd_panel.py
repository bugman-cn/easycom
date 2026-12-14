"""扩展命令面板：多配置文件切换 + 多行快捷发送。

布局：
- 配置文件选择器（ComboBox 可编辑备注 + 新建/删除）
- 命令列表（可选行注释，下方为文本 | 发送(行号) | HEX | CRLF | 删除）
- 底部添加行按钮

持久化：<config_dir>/cmd/index.json + cmd_{id}.json
当前选中配置ID 记忆在 index.json 的 current 字段
"""
import logging
from contextlib import nullcontext
from math import ceil
from time import perf_counter
from uuid import uuid4

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAbstractTextDocumentLayout, QColor, QCursor, QFont, QMouseEvent, QPainter, QPalette,
    QPolygon, QTextCursor, QTextDocument, QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QSizePolicy,
)

from config.app_config import config, get_config_dir, tx_history
from config.command_store import CommandProfilesFullError, CommandRowsFullError, CommandStore
from config.layout import (
    EXT_CMD_DRAG_LINE_HEIGHT,
    EXT_CMD_OUTER_LEFT_MARGIN,
    EXT_CMD_ROW_HEIGHT,
    EXT_CMD_VIEW_RIGHT_MARGIN,
    TOOLTIP_EDGE_GAP_PX,
)
from config.runtime import EMOJI_POPUP_DELAY_MS, EXT_CMD_MAX_CONFIGS, EXT_CMD_MAX_ROWS
from config.theme import THEME_COLORS
from config.ui import EMOJI_BUTTON_TEXTS, EXT_CMD_FONT_SIZE_PT, EXT_CMD_NOTE_FONT_SIZE_PT
from core.data_converter import append_crlf, bytes_to_hex
from gui.editor_focus import clear_editor_focus
from gui.emoji_button import DoubleClickEmojiButton, EmojiButton
from gui.hover_popup import HoverPopup
from gui.rounded_scroll_bar import RoundedScrollBar, configure_combo_popup
from utils import diagnostics
from utils.font_manager import apply_display_fallbacks, get_display_font, get_display_font_css_stack


class _CommandPreview(QTextEdit):
    """整个面板共用一个只读浮层，跟随悬停输入框及其所在行。"""

    _dismiss_button_hint = Signal()

    def __init__(self, panel: QWidget) -> None:
        super().__init__(panel)
        self.setObjectName("extCmdPreview")
        self.setReadOnly(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFont(get_display_font(EXT_CMD_FONT_SIZE_PT))
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.hide()
        self._editor: QLineEdit | None = None
        self._delay = QTimer(self, singleShot=True, interval=EMOJI_POPUP_DELAY_MS)
        self._delay.timeout.connect(self._refresh)
        self._shown_text = ""
        self._reposition_timer = QTimer(self, singleShot=True)
        self._reposition_timer.timeout.connect(self.reposition)

    def eventFilter(self, watched, event) -> bool:
        kind = event.type()
        if isinstance(watched, DraggableSendButton):
            if kind == QEvent.Type.Enter:
                # 仅连接当前按钮。滚动、重排或下次进入时断开，按钮销毁时 Qt 自动断开。
                self._dismiss_button_hint.emit()
                self._dismiss_button_hint.connect(watched.hint.close, Qt.ConnectionType.SingleShotConnection)
            elif kind in (QEvent.Type.Wheel, QEvent.Type.KeyPress, QEvent.Type.FocusIn, QEvent.Type.FocusOut):
                watched.hint.close()
            return False
        if not isinstance(watched, QLineEdit):
            if kind == QEvent.Type.Move or (kind == QEvent.Type.LayoutRequest and watched is self.parentWidget()._rows_container):
                self.schedule_reposition()
            return super().eventFilter(watched, event)
        if kind == QEvent.Type.Enter:
            self._stop()
            self._editor = watched
            watched.textChanged.connect(self._refresh)
            watched.cursorPositionChanged.connect(self._follow_cursor)
            self._delay.start()
        elif watched is self._editor:
            if kind in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
                self._stop()
            elif kind in (QEvent.Type.Resize, QEvent.Type.FontChange):
                self._refresh()
        return False

    def _stop(self) -> None:
        self._delay.stop()
        self._reposition_timer.stop()
        if self._editor is not None:
            self._editor.textChanged.disconnect(self._refresh)
            self._editor.cursorPositionChanged.disconnect(self._follow_cursor)
            self._editor = None
        self.hide()

    def schedule_reposition(self) -> None:
        # 滚动和重排只移动祖先控件，数字按钮自身可能收不到 Move 或 Leave。
        self._dismiss_button_hint.emit()
        if self._editor is not None and not self._reposition_timer.isActive():
            self._reposition_timer.start(0)

    def reposition(self) -> None:
        """滚动、重排后即使鼠标没动，也不要在原位置留下过期内容。"""
        editor = self._editor
        if editor is not None:
            if editor.rect().contains(editor.mapFromGlobal(QCursor.pos())):
                self._refresh()
            else:
                self._stop()

    def _refresh(self) -> None:
        editor = self._editor
        if editor is None or self._delay.isActive():
            return
        text = editor.text()
        if not editor.isVisible() or not text:
            self.hide()
            return
        row = editor.parentWidget()
        panel = self.parentWidget()
        pos = row.mapTo(panel, QPoint())
        above = pos.y() - TOOLTIP_EDGE_GAP_PX
        below = panel.height() - pos.y() - row.height() - TOOLTIP_EDGE_GAP_PX
        # 滚动、布局和光标更新不改变正文。宽度与字体变化仍由 Qt 重新排版。
        if self.width() != row.width():
            self.setFixedWidth(row.width())
        if text != self._shown_text:
            self.setPlainText(text)
            self._shown_text = text
        if self.isHidden():
            self.show()
        self.raise_()
        # 使用实际排版高度，包含中英文、连续 HEX 和 emoji 的自动换行。
        height = ceil(self.document().size().height()) + self.height() - self.viewport().height()
        # 超长注释可能占满视口，必要时从命令输入框上沿起算可用空间。
        if height > max(above, below):
            above += editor.y()
        if max(above, below) <= 0:
            self.hide()
            return
        # 优先在上方完整显示。两侧都放不下时，按较大一侧的空间限制高度。
        height = min(height, max(above, below))
        y = above - height if above >= height else panel.height() - below
        self.setGeometry(pos.x(), y, row.width(), height)
        self._follow_cursor()

    def _follow_cursor(self) -> None:
        # 超长命令超过单侧可用空间时，始终露出正在编辑的部分。
        if self.isVisible() and self._editor is not None:
            cursor = self.textCursor()
            cursor.setPosition(min(self._editor.cursorPosition(), self.document().characterCount() - 1))
            self.setTextCursor(cursor)
            self.ensureCursorVisible()


class _CommandInput(QLineEdit):
    has_note = False

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self.has_note:
            # 无描边填充以控件外沿为界，用 width() 才能覆盖最右一列像素。
            right = self.width()
            size = 10
            painter = QPainter(self)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(THEME_COLORS[config.theme]["command_note_corner"]))
            painter.drawPolygon(QPolygon([QPoint(right - size, 0), QPoint(right, 0), QPoint(right, size)]))


class _NoteDisplay(QWidget):
    """只读注释只需文档排版，首次编辑时再创建完整的 QTextEdit。"""

    def __init__(self, number: QLabel) -> None:
        super().__init__()
        self.number = number
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._doc = QTextDocument(self)
        self._doc.setDefaultFont(number.font())
        self._doc.setDocumentMargin(3)
        self._text = ""

    def text(self) -> str:
        return self._text

    def setPlainText(self, text: str) -> None:
        self._doc.setPlainText(text)
        self._text = self._doc.toPlainText().strip()
        self.number.setVisible(bool(self._text))
        self.setVisible(bool(self._text))
        self._fit()
        self.update()

    def _fit(self) -> None:
        # 与编辑器的 1 px 透明边框及文档边距对齐，进入编辑时保持原行高。
        self._doc.setTextWidth(max(1, self.width() - 2))
        self.setFixedHeight(ceil(self._doc.size().height()) + 2)

    def resizeEvent(self, event) -> None:
        if event.size().width() != event.oldSize().width():
            self._fit()
        super().resizeEvent(event)

    def paintEvent(self, event) -> None:
        context = QAbstractTextDocumentLayout.PaintContext()
        context.palette.setBrush(QPalette.ColorRole.Text, self.number.palette().windowText())
        with QPainter(self) as painter:
            painter.translate(1, 1)
            self._doc.documentLayout().draw(painter, context)


class _CommandNote(QTextEdit):
    """按需创建的行内注释。编号和正文分开，换行后与正文对齐。"""

    def __init__(self, number: QLabel) -> None:
        super().__init__()
        self.number = number
        self.setObjectName("extCmdNote")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAcceptRichText(False)
        self.setTabChangesFocus(True)
        self.setFont(get_display_font(EXT_CMD_NOTE_FONT_SIZE_PT))
        self.setPlaceholderText("输入注释，自动保存")
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._text = ""
        self.textChanged.connect(self._cache_text)
        self.document().setDocumentMargin(3)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)
        self._finish_timer = QTimer(self, singleShot=True)
        self._finish_timer.timeout.connect(self._finish_after_click)
        self.finish()

    def _fit_height(self, size) -> None:
        self.setFixedHeight(ceil(size.height()) + 2 * self.frameWidth())

    def _cache_text(self) -> None:
        self._text = self.toPlainText().strip()

    def text(self) -> str:
        return self._text

    def refresh(self) -> None:
        visible = not self.isReadOnly() or bool(self.text())
        self.number.setVisible(visible)
        self.setVisible(visible)

    def edit(self) -> None:
        self._finish_timer.stop()
        self.setReadOnly(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self.refresh()
        self.setFocus()
        self.moveCursor(QTextCursor.MoveOperation.End)

    def finish(self) -> None:
        self._finish_timer.stop()
        self.setReadOnly(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        if self.toPlainText() != self.text():
            with QSignalBlocker(self):
                self.setPlainText(self.text())
        self.refresh()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
            event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            self.clearFocus()
            return
        super().keyPressEvent(event)

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        if event.reason() == Qt.FocusReason.PopupFocusReason:
            return
        button = QApplication.focusWidget()
        if (event.reason() == Qt.FocusReason.MouseFocusReason and isinstance(button, EmojiButton)
                and self.parentWidget().parentWidget().isAncestorOf(button)):
            # 按下时收起空注释会让按钮移出鼠标。删除按钮还需为第二次点击保留位置。
            delay = QApplication.doubleClickInterval() if isinstance(button, DoubleClickEmojiButton) else 0
            self._finish_timer.start(delay)
        else:
            self.finish()

    def _finish_after_click(self) -> None:
        if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            self._finish_timer.start(25)
        else:
            self.finish()


class DraggableSendButton(QPushButton):
    drag_started = Signal(QPoint)
    drag_moved = Signal(QPoint)
    drag_finished = Signal(QPoint)

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(text, parent)
        self.hint = HoverPopup(self, "左键发送，右键编辑注释，拖动排序", side="left")
        self._press_pos: QPoint | None = None
        self._dragging = False

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
            self._dragging = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._press_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            if not self._dragging and (
                event.position().toPoint() - self._press_pos
            ).manhattanLength() >= QApplication.startDragDistance():
                self._dragging = True
                self.drag_started.emit(self.mapToGlobal(event.position().toPoint()))
            if self._dragging:
                self.drag_moved.emit(self.mapToGlobal(event.position().toPoint()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self.drag_finished.emit(self.mapToGlobal(event.position().toPoint()))
            self._press_pos = None
            self._dragging = False
            return
        self._press_pos = None
        super().mouseReleaseEvent(event)


class ExtCmdPanel(QWidget):
    MAX_CONFIGS = EXT_CMD_MAX_CONFIGS
    MAX_ROWS = EXT_CMD_MAX_ROWS
    SAVE_INTERVAL_MS = 60
    ROW_BUDGET_SECONDS = 0.005

    send_requested = Signal(bytes, bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._store = CommandStore(get_config_dir() / "cmd")
        self._snapshot: list[dict] = []
        self._full_snapshot: list[dict] | None = None
        self._sync_pending = False
        self._loaded = False
        self._loading = False
        self._pending_items: list[dict] = []
        self._pending_item_index = 0
        self._display_font: tuple[str, int] | None = None
        self._configs: list[dict] = []  # [{"id": 1, "note": ""}, ...]
        self._current_idx = 0
        self._rows: list[dict] = []  # [{input, hex_btn, crlf_btn, send_btn, del_btn, row_widget}]
        self._row_pool: list[dict] = []
        self._drag_source_row: dict | None = None
        self._drag_target_slot: int | None = None
        self._drag_line: QFrame | None = None
        self._persistence_paused = False
        self._deferred_save = False
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._do_save_config)
        self._ghost_refresh_timer = QTimer(self)
        self._ghost_refresh_timer.setSingleShot(True)
        self._ghost_refresh_timer.timeout.connect(self._refresh_row_crlf_ghosts)
        self._load_timer = QTimer(self)
        self._load_timer.setSingleShot(True)
        self._load_timer.timeout.connect(self._load_next_row)
        self._build_ui()
        self._preview = _CommandPreview(self)
        self.installEventFilter(self._preview)
        self._scroll.verticalScrollBar().valueChanged.connect(self._preview.schedule_reposition)
        self._rows_container.installEventFilter(self._preview)

    def ensure_loaded(self) -> None:
        if self._loaded or self._loading:
            return
        if self._update_index():
            self._cfg_combo.lineEdit().setPlaceholderText("")
        else:
            self._set_loading_ui(True)
            self._cfg_combo.lineEdit().setPlaceholderText("配置读取失败，将自动重试")
            self._load_timer.start(1000)

    def _set_loading_ui(self, loading: bool) -> None:
        """加载期间锁定配置操作，避免半成品状态被用户修改。"""
        self._rows_container.setEnabled(not loading)
        self._cfg_combo.setEnabled(not loading)
        if loading:
            self._cfg_add_btn.setEnabled(False)
            self._cfg_del_btn.setEnabled(False)
        else:
            self._update_cfg_buttons()
        self._add_row_btn.setEnabled(not loading)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(EXT_CMD_OUTER_LEFT_MARGIN, 0, 0, 0)
        outer.setSpacing(0)

        frame = QFrame()
        frame.setObjectName("extCmdFrame")
        v = QVBoxLayout(frame)
        v.setContentsMargins(0, 2, EXT_CMD_VIEW_RIGHT_MARGIN, 2)
        v.setSpacing(4)

        # 配置文件选择器行
        cfg_row = QHBoxLayout()
        cfg_row.setSpacing(4)
        display_font_css = get_display_font_css_stack()
        self._cfg_combo = QComboBox()
        self._cfg_combo.setEditable(True)
        self._cfg_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        configure_combo_popup(self._cfg_combo)
        self._cfg_combo.setStyleSheet(f"QComboBox {{ font-family: {display_font_css}; }}")
        self._cfg_combo.lineEdit().editingFinished.connect(
            lambda: not self._persistence_paused and self._on_combo_edit_finished()
        )
        self._cfg_combo.currentIndexChanged.connect(self._on_combo_changed)
        cfg_row.addWidget(self._cfg_combo, stretch=1)

        self._cfg_add_btn = EmojiButton(EMOJI_BUTTON_TEXTS["cfg_add"], size=28)
        self._cfg_add_btn.setToolTip("新建配置文件")
        self._cfg_add_btn.clicked.connect(self._add_config)
        cfg_row.addWidget(self._cfg_add_btn)

        self._cfg_del_btn = DoubleClickEmojiButton(EMOJI_BUTTON_TEXTS["cfg_del"], size=28)
        self._cfg_del_btn.doubleClicked.connect(self._del_config)
        cfg_row.addWidget(self._cfg_del_btn)
        v.addLayout(cfg_row)

        # 命令行滚动区
        self._scroll = QScrollArea()
        # 和数字按钮一样，不在鼠标按下时抢走行内注释的焦点。
        self._scroll.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._scroll.setWidgetResizable(True)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBar(RoundedScrollBar(self._scroll))
        self._scroll.setStyleSheet("QScrollArea { border: none; }")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._rows_container = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_container)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(2)

        # 添加行按钮：放在滚动内容末尾，始终跟随最后一条命令下方
        self._add_row_btn = EmojiButton(EMOJI_BUTTON_TEXTS["row_add"], size=38)
        self._add_row_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._add_row_btn.setToolTip("添加命令行")
        self._add_row_btn.clicked.connect(self.add_row)
        self._rows_layout.addWidget(self._add_row_btn, alignment=Qt.AlignmentFlag.AlignHCenter)
        self._rows_layout.addStretch()

        self._scroll.setWidget(self._rows_container)
        v.addWidget(self._scroll, stretch=1)

        self._drag_line = QFrame(self._rows_container)
        self._drag_line.setFrameShape(QFrame.Shape.HLine)
        self._drag_line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._drag_line.hide()

        outer.addWidget(frame)

    # ---------- 索引与窗口间同步 ----------
    @property
    def _current_id(self) -> int:
        return self._configs[self._current_idx]["id"]

    def _update_index(self, **changes) -> bool:
        try:
            index = self._store.update_index(**changes)
            # 备注不影响当前窗口的选择。
            cid = self._current_id if "rename" in changes else index["current"]
            self._apply_index(index, cid)
            return True
        except CommandProfilesFullError:
            # 保留自己的选择，不能切到另一窗口刚创建的配置。
            self.sync_from_disk()
            QMessageBox.warning(
                self, "未新建扩展命令配置",
                f"其他窗口已新增配置，当前已达到 {self.MAX_CONFIGS} 份上限。",
            )
            return False
        except (OSError, ValueError):
            diagnostics.event(logging.WARNING, "扩展命令索引保存失败", key="cmd.index", exc_info=True)
            if "rename" not in changes:
                self._refresh_combo()
            return False

    def sync_from_disk(self) -> bool | None:
        """只读刷新。未展开过的面板首次打开时直接加载最新数据。"""
        if not self._configs:
            return
        if self._persistence_paused or self._loading or self._drag_source_row is not None:
            self._sync_pending = True
            return
        try:
            self._apply_index(self._store.read_index(), self._current_id)
        except (OSError, ValueError):
            diagnostics.event(logging.WARNING, "扩展命令同步失败", key="cmd.sync", exc_info=True)
            return False

    def _resume_sync(self) -> None:
        if self._sync_pending:
            self._sync_pending = False
            QTimer.singleShot(0, self.sync_from_disk)

    def _apply_index(self, index: dict, cid: int) -> None:
        files = index["files"]
        pos = next((i for i, item in enumerate(files) if item["id"] == cid),
                   min(self._current_idx, len(files) - 1))
        switched = not self._configs or self._current_id != files[pos]["id"]
        # 先取得完整快照再切换，读取失败时保留本窗口原有的选择和命令。
        if switched:
            items = self._store.read_rows(files[pos]["id"])
        if switched or files != self._configs:
            self._configs = files
            self._current_idx = pos
            self._refresh_combo(keep_draft=not switched)
        if switched:
            self._save_timer.stop()
            self._full_snapshot = None
            self._begin_async_config_load(items)
        elif not self._deferred_save and not self._save_timer.isActive() and self._loaded:
            # 未提交的本地输入在保存时与磁盘数据合并，不在此处覆盖。
            items = self._store.read_rows(self._current_id)
            self._load_timer.stop()  # 新快照取代上一轮尚未呈现的部分。
            self._pending_items = []
            if self._full_snapshot is not None:
                # 仅在磁盘内容有变化时重试，避免锁文件通知引发循环保存。
                if items != self._full_snapshot:
                    self._schedule_save()
            elif items != self._snapshot:
                self._apply_rows(items)

    def _refresh_combo(self, keep_draft: bool = False) -> None:
        edit = self._cfg_combo.lineEdit()
        draft = edit.text() if keep_draft and edit.isModified() else None
        cursor = edit.cursorPosition()
        combo = self._cfg_combo
        # 按配置 ID 增删候选，避免 clear() 清空正在编辑的名称及其撤销栈。
        # 删除当前项之前的候选也会让 QComboBox 重设编辑器、清空撤销栈。
        # 草稿存在时让持久模型索引跟随增删，最后只重置下拉视图。
        with QSignalBlocker(combo), (QSignalBlocker(combo.model()) if draft is not None else nullcontext()):
            ids = {c["id"] for c in self._configs}
            for i in reversed(range(combo.count())):
                if combo.itemData(i) not in ids:
                    combo.removeItem(i)
            for i, item in enumerate(self._configs):
                label = item["note"] or f"配置文件{item['id']}"
                if combo.itemData(i) != item["id"]:
                    combo.insertItem(i, label, item["id"])
                elif combo.itemText(i) != label:
                    combo.setItemText(i, label)
            if combo.currentIndex() != self._current_idx:
                combo.setCurrentIndex(self._current_idx)
            if draft is not None and edit.text() != draft:
                edit.setText(draft)
                edit.setModified(True)
                edit.setCursorPosition(cursor)
        if draft is not None:
            combo.view().reset()
        self._update_cfg_buttons()

    def _on_combo_changed(self, index: int) -> None:
        if 0 <= index < len(self._configs) and index != self._current_idx:
            cid = self._configs[index]["id"]
            if self.flush_pending():
                self._update_index(select=cid)
            else:
                self._refresh_combo()

    def _on_combo_edit_finished(self) -> bool:
        if not self._configs or self._loading:
            return True
        combo = self._cfg_combo
        edit = combo.lineEdit()
        if edit.isModified():
            edit.setModified(False)
            if not self._update_index(rename=(self._current_id, edit.text().strip())):
                edit.setModified(True)
                return False
        # 若撤销了全部本地输入，结束编辑时恢复其他窗口刚修改的名称。
        if combo.currentIndex() == self._current_idx and edit.text() != combo.itemText(self._current_idx):
            combo.setEditText(combo.itemText(self._current_idx))
        return True

    def _update_cfg_buttons(self) -> None:
        self._cfg_add_btn.setEnabled(len(self._configs) < self.MAX_CONFIGS)
        self._cfg_del_btn.setEnabled(True)
        self._cfg_del_btn.setToolTip("双击重置当前配置文件" if len(self._configs) <= 1 else "双击删除当前配置文件")

    # ---------- 配置增删 ----------
    def _add_config(self) -> None:
        if len(self._configs) < self.MAX_CONFIGS and self.flush_pending():
            self._update_index(add=True)

    def _del_config(self) -> None:
        if self._configs:
            cid = self._current_id
            if self.flush_pending():
                self._update_index(remove=cid)

    # ---------- 命令行加载/保存 ----------
    def _recycle_row(self, row: dict) -> None:
        """从布局剥离并留给下一次配置切换复用。"""
        if isinstance(row["note"], _CommandNote):
            row["note"].finish()
        row["row_widget"].hide()
        self._rows_layout.removeWidget(row["row_widget"])
        # 留在原容器中，复用时无需重新应用整棵子控件的样式。
        self._row_pool.append(row)

    def _clear_rows(self) -> None:
        for row in self._rows:
            self._recycle_row(row)
        self._rows.clear()

    def _finish_config_load(self) -> None:
        self._resume_sync()
        self._renumber()
        self._update_add_row_btn()
        self._update_del_buttons()
        self._nudge_scroll()
        self._ghost_refresh_timer.start()
        self._preview.schedule_reposition()

    def _begin_async_config_load(self, items: list[dict]) -> None:
        self._load_timer.stop()
        self._clear_rows()
        self._snapshot = items
        self._pending_items = items
        self._pending_item_index = 0
        self._loaded = False
        self._loading = True
        self._set_loading_ui(True)
        self._load_timer.start(0)

    def _load_next_row(self) -> None:
        if self._loaded:
            # 分批同步期间仍允许编辑。拖动或本地保存优先，随后按最新磁盘内容合并。
            if self._drag_source_row is not None or self._persistence_paused:
                self._sync_pending = True
            else:
                self._apply_rows(self._pending_items)
            return
        if not self._loading:
            self.ensure_loaded()
            return

        start = self._pending_item_index
        deadline = perf_counter() + self.ROW_BUDGET_SECONDS
        while self._pending_item_index < len(self._pending_items):
            self._add_row_widget(self._pending_items[self._pending_item_index])
            self._pending_item_index += 1
            if perf_counter() >= deadline:
                break
        self._rows_layout.activate()
        for row in self._rows[start:]:
            self._update_row_crlf_ghost(row)
        if self._pending_item_index < len(self._pending_items):
            self._load_timer.start(0)
            return

        self._pending_items = []
        self._pending_item_index = 0
        self._loading = False
        self._loaded = True
        self._set_loading_ui(False)
        self._finish_config_load()

    def set_persistence_paused(self, paused: bool) -> None:
        self._persistence_paused = paused
        if paused:
            self._deferred_save |= self._save_timer.isActive()
            self._save_timer.stop()
        else:
            if self._deferred_save:
                self._deferred_save = False
                self._schedule_save()
            self._resume_sync()

    def flush_pending(self) -> bool:
        """在切换配置或关闭窗口前提交防抖期间的编辑。"""
        if not self._on_combo_edit_finished():
            return False
        if self._deferred_save or self._save_timer.isActive() or self._full_snapshot is not None:
            self._deferred_save = False
            self._save_timer.stop()
            return self._do_save_config()
        return True

    def _do_save_config(self) -> bool:
        if not self._loaded:
            return True
        edited = [
            {"id": row["id"], "text": row["input"].text(),
             "note": row["note"].text() if row["note"] is not None else "",
             "hex": row["hex_btn"].isChecked(), "crlf": row["crlf_btn"].isChecked()}
            for row in self._rows
        ]
        try:
            items = self._store.save_rows(self._current_id, self._snapshot, edited)
        except CommandRowsFullError as exc:
            first_conflict = self._full_snapshot is None
            self._full_snapshot = exc.latest
            if first_conflict:
                QMessageBox.warning(
                    self, "扩展命令未保存",
                    f"其他窗口也新增了命令，合并后超过 {self.MAX_ROWS} 行。\n"
                    "已保留当前窗口的编辑。请在任一窗口删除多余命令，腾出空间后将自动重试。",
                )
            return False
        except (OSError, ValueError) as exc:
            busy = isinstance(exc, BlockingIOError)
            if not busy:
                diagnostics.event(logging.WARNING, "扩展命令保存失败", key="cmd.save", exc_info=True)
            if self._persistence_paused:
                self._deferred_save = True
            else:
                self._save_timer.start(50 if busy else 500)
            return False
        self._full_snapshot = None
        if items is None:
            self.sync_from_disk()
        elif items == edited:
            self._snapshot = items
        elif self._drag_source_row is not None:
            # 已经提交的本地字段不应在松手时再次覆盖远端修改。
            # 此刻界面尚未合入远端新增行，必须以本地可见值为基线。
            self._snapshot = edited
            self._sync_pending = True
        else:
            self._snapshot = edited
            self._apply_rows(items)
        return True

    def _schedule_save(self) -> None:
        # 中断尚未完成的同步，保存时重新读取磁盘并保留其余变化。
        if self._loaded:
            self._load_timer.stop()
            self._pending_items = []
        # 持续输入也按固定间隔提交，不等待用户停下。
        if self._persistence_paused:
            self._deferred_save = True
        elif self._loaded and not self._save_timer.isActive():
            self._save_timer.start(self.SAVE_INTERVAL_MS)

    def _apply_rows(self, items: list[dict]) -> None:
        """按稳定 ID 分批更新。每次让出事件循环前，快照必须与可编辑的行一致。"""
        deadline = perf_counter() + self.ROW_BUDGET_SECONDS
        before = {item["id"]: item for item in self._snapshot}
        target = {item["id"]: item for item in items}
        by_id = {row["id"]: row for row in self._rows}
        start = len(self._rows)
        removed = [key for key in by_id if key not in target]
        changed = [key for key in target if before.get(key) != target[key]]
        for key in removed + changed:
            if key not in target:
                self._recycle_row(by_id.pop(key))
                del before[key]
            else:
                if key in by_id:
                    self._set_row_data(by_id[key], target[key])
                else:
                    self._add_row_widget(target[key])
                    by_id[key] = self._rows[-1]
                before[key] = target[key]
            if perf_counter() >= deadline:
                break

        if len(self._rows) > start:
            self._rows_layout.activate()
            for row in self._rows[start:]:
                self._update_row_crlf_ghost(row)

        complete = before == target
        if complete:
            self._pending_items = []
            self._snapshot = items
        else:
            self._pending_items = items
            self._snapshot = [before[key] for key in by_id]
            self._load_timer.start(0)
        order = target if complete else by_id
        if not removed and [row["id"] for row in self._rows] == list(order):
            self._update_add_row_btn()
            return
        self._rows = [by_id[key] for key in order]
        for index, row in enumerate(self._rows):
            widget = row["row_widget"]
            if self._rows_layout.indexOf(widget) != index:
                self._rows_layout.removeWidget(widget)
                self._rows_layout.insertWidget(index, widget)
        self._renumber()
        self._update_add_row_btn()
        self._update_del_buttons()
        self._preview.schedule_reposition()

    # ---------- 命令行控件 ----------
    @staticmethod
    def _hex_clean(text: str) -> str:
        return "".join(ch for ch in text.upper() if ch in "0123456789ABCDEF")

    @classmethod
    def _hex_format_pairs(cls, text: str) -> str:
        cleaned = cls._hex_clean(text)
        return " ".join(cleaned[i:i + 2] for i in range(0, len(cleaned), 2))

    @classmethod
    def _hex_to_bytes_lenient(cls, text: str) -> bytes:
        cleaned = cls._hex_clean(text)
        if not cleaned:
            return b""
        if len(cleaned) % 2:
            cleaned = "0" + cleaned
        return bytes.fromhex(cleaned)

    @classmethod
    def _hex_normalize_for_send(cls, text: str) -> tuple[str, bytes]:
        cleaned = cls._hex_clean(text)
        if not cleaned:
            return "", b""
        if len(cleaned) % 2:
            cleaned = cleaned[:-1] + "0" + cleaned[-1]
        normalized = cls._hex_format_pairs(cleaned)
        return normalized, bytes.fromhex(cleaned)

    @classmethod
    def _map_hex_cursor_pos(cls, raw_text: str, normalized_text: str, old_pos: int) -> int:
        old_pos = max(0, min(old_pos, len(raw_text)))
        nibble_count = len(cls._hex_clean(raw_text[:old_pos]))
        total_nibbles = len(cls._hex_clean(normalized_text))
        nibble_count = min(nibble_count, total_nibbles)
        if nibble_count <= 0:
            return 0
        return nibble_count + (nibble_count - 1) // 2

    def _set_row_text(self, row: dict, text: str, cursor_pos: int | None = None) -> None:
        row["syncing"] = True
        row["input"].setText(text)
        if cursor_pos is None:
            row["input"].setCursorPosition(len(text))
        else:
            row["input"].setCursorPosition(max(0, min(cursor_pos, len(text))))
        row["syncing"] = False

    def _on_row_text_changed(self, row: dict) -> None:
        if row.get("syncing", False):
            return
        if row["hex_btn"].isChecked():
            raw = row["input"].text()
            old_pos = row["input"].cursorPosition()
            normalized = self._hex_format_pairs(raw)

            if normalized != raw:
                new_pos = self._map_hex_cursor_pos(raw, normalized, old_pos)
                self._set_row_text(row, normalized, cursor_pos=new_pos)
        self._schedule_save()

    def _on_row_hex_toggled(self, row: dict, checked: bool) -> None:
        if row["syncing"]:
            return
        text = row["input"].text()
        if checked:
            if text:
                encoded = text.encode(config.tx_encoding, errors="replace")
                self._set_row_text(row, bytes_to_hex(encoded))
        else:
            if text:
                raw = self._hex_to_bytes_lenient(text)
                self._set_row_text(row, raw.decode(config.tx_encoding, errors="replace"))
        self._schedule_save()

    def _ensure_note(self, row: dict, *, editing: bool = False) -> _CommandNote | _NoteDisplay:
        previous = row["note"]
        if previous is not None and (not editing or isinstance(previous, _CommandNote)):
            return previous
        stack = row["row_widget"].layout()
        if previous is None:
            number = QLabel(f"[{row['send_btn'].text()}]")
            number.setObjectName("extCmdNumber")
            number.setFont(get_display_font(EXT_CMD_NOTE_FONT_SIZE_PT))
            number.setContentsMargins(3, 4, 0, 0)
            line = QHBoxLayout()
            line.setSpacing(2)
            line.addWidget(number, alignment=Qt.AlignmentFlag.AlignTop)
            stack.insertLayout(0, line)
            note = _CommandNote(number) if editing else _NoteDisplay(number)
            line.addWidget(note, stretch=1)
        else:
            note = _CommandNote(previous.number)
            note.setPlainText(previous.text())
            stack.itemAt(0).layout().replaceWidget(previous, note)
            previous.hide()
            previous.deleteLater()
        row["note"] = note
        if editing:
            note.textChanged.connect(lambda: self._on_note_changed(row))
        return note

    def _edit_note(self, row: dict) -> None:
        note = self._ensure_note(row, editing=True)
        note.edit()
        QTimer.singleShot(0, lambda: self._scroll.ensureWidgetVisible(note, 0, 4))

    def _on_note_changed(self, row: dict) -> None:
        note = row["note"]
        note.refresh()
        row["input"].has_note = bool(note.text())
        row["input"].update()
        if not row["syncing"]:
            self._schedule_save()

    def _set_row_data(self, row: dict, item: dict, *, reused: bool = False) -> None:
        row["syncing"] = True
        row["id"] = item["id"]
        # 复用其他命令的控件时，即使内容相同也要清除旧撤销栈和选区。
        if reused or row["input"].text() != item["text"]:
            row["input"].setText(item["text"])
        row["hex_btn"].setChecked(item["hex"])
        row["crlf_btn"].setChecked(item["crlf"])
        text = item.get("note", "").strip()
        if text or row["note"] is not None:
            note = self._ensure_note(row)
            if reused or note.text() != text:
                note.setPlainText(text)
                if isinstance(note, _NoteDisplay):
                    row["input"].has_note = bool(note.text())
                    row["input"].update()
        row["syncing"] = False

    def _add_row_widget(self, item: dict | None = None) -> None:
        if item is None:
            item = {"id": uuid4().hex, "text": "", "hex": False, "crlf": True}
        reused = bool(self._row_pool)
        if reused:
            row_data = self._row_pool.pop()
            row_data["drag_overlay"].hide()
        else:
            row_data = self._create_row_widget(item["text"], item["hex"], item["crlf"])
        self._set_row_data(row_data, item, reused=reused)
        if self._display_font is not None:
            row_data["input"].setFont(self._cfg_combo.font())

        insert_idx = self._rows_layout.indexOf(self._add_row_btn)
        self._rows_layout.insertWidget(insert_idx, row_data["row_widget"])
        self._rows.append(row_data)
        row_data["send_btn"].setText(str(len(self._rows)))
        if row_data["note"] is not None:
            row_data["note"].number.setText(f"[{len(self._rows)}]")
        row_data["row_widget"].show()
        self._sync_row_ghost_font(row_data)

    def _create_row_widget(self, text: str, hex_checked: bool, crlf_checked: bool) -> dict:
        row_widget = QWidget()
        row_widget.setObjectName("extCmdRow")
        row_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        stack = QVBoxLayout(row_widget)
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(0)
        row_layout = QHBoxLayout()
        stack.addLayout(row_layout)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(3)

        inp = _CommandInput()
        inp.setObjectName("extCmdInput")
        inp.installEventFilter(self._preview)
        inp.setFrame(False)
        inp.setFixedHeight(EXT_CMD_ROW_HEIGHT)
        inp.setClearButtonEnabled(True)
        inp.setText(text)
        row_layout.addWidget(inp, stretch=1)

        send_btn = DraggableSendButton("0")
        # 右键按下时先保留旧注释的焦点，防止空注释提前收起，让光标下的行发生变化。
        send_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        send_btn.installEventFilter(self._preview)
        send_btn.setFixedSize(EXT_CMD_ROW_HEIGHT, EXT_CMD_ROW_HEIGHT)
        row_layout.addWidget(send_btn)

        hex_btn = EmojiButton(EMOJI_BUTTON_TEXTS["hex_mode"], checkable=True, size=32)
        hex_btn.setChecked(hex_checked)
        hex_btn.toggled.connect(lambda v, b=hex_btn: b.setToolTip("HEX发送: 启用" if v else "HEX发送: 禁用"))
        hex_btn.setToolTip("HEX发送: 启用" if hex_checked else "HEX发送: 禁用")
        row_layout.addWidget(hex_btn)

        crlf_btn = EmojiButton(EMOJI_BUTTON_TEXTS["crlf_mode"], checkable=True, size=32)
        crlf_btn.setChecked(crlf_checked)
        row_layout.addWidget(crlf_btn)

        del_btn = DoubleClickEmojiButton(EMOJI_BUTTON_TEXTS["row_delete"], size=32)
        del_btn.setToolTip("双击删除命令行")
        del_btn.doubleClicked.connect(lambda: self.remove_row(row_widget))
        row_layout.addWidget(del_btn)

        row_data = {
            "input": inp,
            "note": None,
            "hex_btn": hex_btn,
            "crlf_btn": crlf_btn,
            "send_btn": send_btn,
            "del_btn": del_btn,
            "row_widget": row_widget,
            "syncing": False,
        }
        send_btn.clicked.connect(lambda _checked=False, r=row_data: self._on_send_row(r))
        # 等系统发出上下文菜单事件再展开，避免右键释放时触发新编辑框的粘贴菜单。
        send_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        send_btn.customContextMenuRequested.connect(lambda _pos: self._edit_note(row_data))

        drag_overlay = QFrame(row_widget)
        drag_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        drag_overlay.hide()
        row_data["drag_overlay"] = drag_overlay

        send_btn.drag_started.connect(lambda pos, r=row_data: self._start_row_drag(r, pos))
        send_btn.drag_moved.connect(self._move_row_drag)
        send_btn.drag_finished.connect(self._finish_row_drag)

        ghost_lbl = QLabel("\\r\\n", inp)
        ghost_lbl.setObjectName("crlfGhost")
        ghost_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        ghost_lbl.hide()
        row_data["ghost_lbl"] = ghost_lbl

        inp.textChanged.connect(lambda _t, r=row_data: self._on_row_text_changed(r))
        inp.textChanged.connect(lambda _t, r=row_data: self._update_row_crlf_ghost(r))
        hex_btn.toggled.connect(lambda checked, r=row_data: self._on_row_hex_toggled(r, checked))
        hex_btn.toggled.connect(lambda _checked, r=row_data: self._update_row_crlf_ghost(r))
        crlf_btn.toggled.connect(lambda _checked, r=row_data: self._update_row_crlf_tooltip(r))
        crlf_btn.toggled.connect(lambda _checked, r=row_data: self._update_row_crlf_ghost(r))
        self._update_row_crlf_tooltip(row_data)

        crlf_btn.toggled.connect(lambda _checked, r=row_data: not r["syncing"] and self._schedule_save())
        return row_data

    def _refresh_row_crlf_ghosts(self) -> None:
        for row in self._rows:
            self._update_row_crlf_ghost(row)

    def add_row(self) -> None:
        if len(self._rows) >= self.MAX_ROWS:
            return
        self._add_row_widget()
        self._ghost_refresh_timer.start()
        self._renumber()
        self._update_add_row_btn()
        self._update_del_buttons()
        self._schedule_save()
        self._nudge_scroll()
        QTimer.singleShot(0, self._ensure_add_btn_clickable)

    def remove_row(self, row_widget: QWidget) -> None:
        if self._drag_source_row is not None:
            self._finish_row_drag(row_widget.mapToGlobal(QPoint(0, 0)))
        for i, row in enumerate(self._rows):
            if row["row_widget"] is row_widget:
                self._recycle_row(row)
                del self._rows[i]
                break
        self._renumber()
        self._update_add_row_btn()
        self._update_del_buttons()
        self._schedule_save()

    def _drag_color(self) -> str:
        return THEME_COLORS.get(config.theme, THEME_COLORS["dark"])["highlight"]

    def _start_row_drag(self, row: dict, global_pos: QPoint) -> None:
        if row not in self._rows or len(self._rows) < 2:
            return
        self._drag_source_row = row
        overlay = row["drag_overlay"]
        overlay.setGeometry(row["row_widget"].rect())
        overlay.setStyleSheet(
            f"QFrame {{ border: 2px solid {self._drag_color()}; border-radius: 4px; background: transparent; }}"
        )
        overlay.show()
        overlay.raise_()
        self._drag_line.setStyleSheet(f"QFrame {{ border: none; background: {self._drag_color()}; min-height: 3px; max-height: 3px; }}")
        self._move_row_drag(global_pos)

    def _drag_slot_at(self, global_pos: QPoint) -> int:
        local_pos = self._rows_container.mapFromGlobal(global_pos)
        for index, row in enumerate(self._rows):
            widget = row["row_widget"]
            if local_pos.y() < widget.geometry().center().y():
                return index
        return len(self._rows)

    def _move_row_drag(self, global_pos: QPoint) -> None:
        if self._drag_source_row is None:
            return
        slot = self._drag_slot_at(global_pos)
        self._drag_target_slot = slot
        line_y = self._add_row_btn.geometry().top() - 2
        if slot < len(self._rows):
            line_y = self._rows[slot]["row_widget"].geometry().top() - 2
        self._drag_line.setGeometry(0, max(0, line_y), self._rows_container.width(), EXT_CMD_DRAG_LINE_HEIGHT)
        self._drag_line.show()
        self._drag_line.raise_()

    def _finish_row_drag(self, global_pos: QPoint) -> None:
        if self._drag_source_row is None:
            return
        self._move_row_drag(global_pos)
        source_row = self._drag_source_row
        source_index = self._rows.index(source_row)
        target_slot = self._drag_target_slot
        self._clear_row_drag()
        if target_slot is None:
            return
        target_index = target_slot - (1 if target_slot > source_index else 0)
        if target_index == source_index:
            return
        self._rows.pop(source_index)
        self._rows.insert(max(0, min(target_index, len(self._rows))), source_row)
        for row in self._rows:
            self._rows_layout.removeWidget(row["row_widget"])
        for index, row in enumerate(self._rows):
            self._rows_layout.insertWidget(index, row["row_widget"])
        self._renumber()
        self._schedule_save()
        self._nudge_scroll()

    def _clear_row_drag(self) -> None:
        if self._drag_source_row is not None:
            self._drag_source_row["drag_overlay"].hide()
        self._drag_source_row = None
        self._drag_target_slot = None
        self._drag_line.hide()
        self._resume_sync()

    def _renumber(self) -> None:
        for i, row in enumerate(self._rows):
            row["send_btn"].setText(str(i + 1))
            if row["note"] is not None:
                row["note"].number.setText(f"[{i + 1}]")

    def _update_del_buttons(self) -> None:
        enabled = len(self._rows) > 0
        for row in self._rows:
            row["del_btn"].setEnabled(enabled)

    def _update_add_row_btn(self) -> None:
        self._add_row_btn.setEnabled(len(self._rows) < self.MAX_ROWS)

    # ---------- 发送 ----------
    def _on_send_row(self, row: dict) -> None:
        # 数字按钮在按下时保留焦点，确认左键点击后再结束编辑，避免提前改变行位置。
        clear_editor_focus(self.window())
        if row in self._rows:
            self._on_send(self._rows.index(row))

    def _on_send(self, row_index: int) -> None:
        if row_index < 0 or row_index >= len(self._rows):
            return
        row = self._rows[row_index]
        text = row["input"].text()
        original_text = text
        le_bytes = config.tx_line_ending.encode("ascii")
        if row["hex_btn"].isChecked():
            if not text.strip():
                data = le_bytes
            else:
                normalized, data = self._hex_normalize_for_send(text)
                if normalized and normalized != text:
                    self._set_row_text(row, normalized)
                    self._update_row_crlf_ghost(row)
                    QTimer.singleShot(0, lambda r=row: self._update_row_crlf_ghost(r))
                    self._schedule_save()
                if row["crlf_btn"].isChecked():
                    data += le_bytes
        else:
            if not text:
                if row["crlf_btn"].isChecked():
                    data = le_bytes
                else:
                    return
            else:
                if row["crlf_btn"].isChecked():
                    text = append_crlf(text, config.tx_line_ending)
                data = text.encode(config.tx_encoding, errors="replace")
        if data:
            self.send_requested.emit(data, row["hex_btn"].isChecked())
            tx_history.add(original_text, row["hex_btn"].isChecked(), row["crlf_btn"].isChecked())

    # ---------- 样式 ----------
    @staticmethod
    def _line_ending_text() -> str:
        return config.tx_line_ending.replace("\r", "\\r").replace("\n", "\\n")

    def _update_row_crlf_tooltip(self, row: dict) -> None:
        btn = row.get("crlf_btn")
        if btn is None:
            return
        le_display = self._line_ending_text()
        btn.setToolTip(f"追加{le_display}: 启用" if btn.isChecked() else f"追加{le_display}: 禁用")

    def refresh_line_ending_ui(self) -> None:
        for row in self._rows:
            self._update_row_crlf_tooltip(row)
            self._update_row_crlf_ghost(row)

    def _sync_row_ghost_font(self, row: dict) -> None:
        ghost = row.get("ghost_lbl")
        if ghost is not None:
            ghost.setFont(row["input"].font())

    def _update_row_crlf_ghost(self, row: dict) -> None:
        ghost = row.get("ghost_lbl")
        if ghost is None:
            return

        if not row["crlf_btn"].isChecked():
            ghost.hide()
            return

        le = config.tx_line_ending
        ghost.setText(" " + " ".join(f"{b:02X}" for b in le.encode("ascii")) if row["hex_btn"].isChecked() else le.replace("\r", "\\r").replace("\n", "\\n"))
        self._sync_row_ghost_font(row)
        ghost.adjustSize()

        inp = row["input"]
        content = inp.textMargins()
        fm = inp.fontMetrics()
        text_w = fm.horizontalAdvance(inp.displayText())

        lw = ghost.sizeHint().width()
        lh = ghost.sizeHint().height()
        x = content.left() + text_w + 5
        y = max(0, (inp.height() - lh) // 2) + 1

        # ponytail: 输入文本+幽灵文本总宽度超出可见区时，隐藏幽灵文本避免覆盖
        total_w = text_w + 5 + lw + content.right()
        if total_w > inp.width():
            ghost.hide()
            return

        ghost.setGeometry(x, y, lw, lh)
        ghost.show()
        ghost.raise_()

    def _nudge_scroll(self) -> None:
        """触发布局重算，让滚动条范围与当前命令行数量同步。"""
        self._rows_container.adjustSize()
        self._scroll.updateGeometry()
        vbar = self._scroll.verticalScrollBar()
        if vbar is not None:
            vbar.show()
            vbar.update()

    def _ensure_add_btn_clickable(self) -> None:
        """确保添加按钮在可视区域内，避免新增到末尾后落到不可点击区域。"""
        vbar = self._scroll.verticalScrollBar()
        if vbar is not None:
            vbar.setValue(vbar.maximum())
        self._scroll.ensureWidgetVisible(self._add_row_btn, 0, 6)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._nudge_scroll)
        self._ghost_refresh_timer.start(0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._ghost_refresh_timer.start(0)
        self._preview.schedule_reposition()

    # ---------- 字体 ----------
    def set_display_font(self, family: str, size: int) -> None:
        """设置所有文本输入控件的显示字体（cfg_combo + 各行 QLineEdit）。"""
        self._display_font = (family, size)
        font = QFont()
        apply_display_fallbacks(font, family if family else None)
        font.setPointSize(size)
        self._cfg_combo.setFont(font)
        if self._cfg_combo.lineEdit():
            self._cfg_combo.lineEdit().setFont(font)
        for row in self._rows:
            row["input"].setFont(font)
            self._sync_row_ghost_font(row)
            self._update_row_crlf_ghost(row)
