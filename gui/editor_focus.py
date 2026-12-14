"""主窗口和设置对话框共用的文本编辑焦点规则。"""
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit, QWidget,
)


def clear_editor_focus(window: QWidget, click_pos: QPoint | None = None) -> None:
    """沿用控件自身的失焦逻辑，保留输入内容、搜索结果和选区。"""
    editor = window.focusWidget()
    if isinstance(editor, (QLineEdit, QPlainTextEdit, QTextEdit, QAbstractSpinBox)) or (
        isinstance(editor, QComboBox) and editor.isEditable()
    ):
        # 输入控件边框等位置的点击也可能冒泡到窗口。
        if click_pos is None or not editor.rect().contains(editor.mapFromGlobal(click_pos)):
            editor.clearFocus()


class EditorFocusFilter(QObject):
    """只处理冒泡到窗口的空白点击。可拖动的标题栏会自行接收鼠标事件，单独监听。"""

    def __init__(self, window: QWidget, title_bar: QWidget) -> None:
        super().__init__(window)
        window.installEventFilter(self)
        title_bar.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        kind = event.type()
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            clear_editor_focus(self.parent(), event.globalPosition().toPoint())
        elif kind == QEvent.Type.WindowDeactivate and watched is self.parent():
            # 避免从桌面切回时自动恢复旧编辑器，同时保留临时弹出菜单的焦点。
            if QApplication.activePopupWidget() is None:
                clear_editor_focus(watched)
        return False
