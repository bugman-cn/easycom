"""普通接收和终端共用的手动导出。Qt 文档和对话框只在界面线程使用。"""
from __future__ import annotations

from PySide6.QtCore import QObject, QThreadPool, Signal, Slot
from PySide6.QtWidgets import QFileDialog, QMessageBox, QPlainTextEdit, QPushButton, QTextEdit, QWidget

from utils.file_logger import log_filename, write_export


class TextExporter(QObject):
    """每个窗口一次导出一份快照，切换模式也不会重复保存。"""

    busy_changed = Signal(bool)
    _finished = Signal(str)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.busy = False
        self._finished.connect(self._finish)

    def bind(self, button: QPushButton, editor: QPlainTextEdit | QTextEdit) -> None:
        button.setDisabled(self.busy)
        self.busy_changed.connect(button.setDisabled)
        button.clicked.connect(lambda: self.save(editor))

    def save(self, editor: QPlainTextEdit | QTextEdit) -> None:
        if self.busy:
            return
        # 在文件对话框打开前确定内容。后续接收、清屏及切换面板都不影响这份快照。
        raw = editor.document().toRawText()
        panel = getattr(editor.window(), "config_panel", None)
        port = panel.port_combo.currentText() if panel else ""
        note = panel.note_edit.text() if panel else ""
        self.busy = True
        self.busy_changed.emit(True)
        try:
            path, _ = QFileDialog.getSaveFileName(
                self.parent(), "保存接收数据", log_filename(port, note),
                "Text Files (*.txt);;Log Files (*.log);;All Files (*)",
            )
            if not path:
                self._finish("")
                return
            QThreadPool.globalInstance().start(lambda: self._write(path, raw))
        except Exception as exc:
            self._finish(str(exc) or type(exc).__name__)

    def _write(self, path: str, raw: str) -> None:
        try:
            write_export(path, raw)
        except Exception as exc:
            self._finished.emit(str(exc) or type(exc).__name__)
        else:
            self._finished.emit("")

    @Slot(str)
    def _finish(self, error: str) -> None:
        if error:
            QMessageBox.warning(self.parent(), "保存失败", error)
        self.busy = False
        self.busy_changed.emit(False)
