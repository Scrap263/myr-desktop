"""Modal dialogs for move confirmation, undo, and local cache/feedback management."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from .core import Document, Store


def _label(text: str, name: str, wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    widget.setObjectName(name)
    widget.setWordWrap(wrap)
    return widget


class ConfirmMovesDialog(QDialog):
    def __init__(self, parent, selected: list[tuple[Document, str]]):
        super().__init__(parent)
        self.setWindowTitle("Проверить перемещение")
        self.resize(720, 440)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.addWidget(_label(f"Переместить файлов: {len(selected)}?", "emptyTitle"))
        layout.addWidget(_label(
            "Проверьте папки назначения. При совпадении имён файл получит новый номер.",
            "muted", wrap=True,
        ))
        preview = QTableWidget(len(selected), 2)
        preview.setHorizontalHeaderLabels(["Документ", "Куда"])
        preview.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        preview.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        preview.setColumnWidth(0, 230)
        preview.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        preview.verticalHeader().hide()
        preview.verticalHeader().setDefaultSectionSize(62)
        preview.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for row, (doc, folder) in enumerate(selected):
            for col, value in enumerate([Path(doc.path).name, f"{Path(folder).name}\n{folder}"]):
                item = QTableWidgetItem(value)
                item.setToolTip(doc.path if col == 0 else folder)
                preview.setItem(row, col, item)
        layout.addWidget(preview, 1)
        layout.addWidget(_label(
            "После переноса ваш выбор запомнится. Файлы можно вернуть через «Историю».",
            "muted", wrap=True,
        ))
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("Вернуться", QDialogButtonBox.ButtonRole.RejectRole)
        confirm = buttons.addButton("Переместить", QDialogButtonBox.ButtonRole.AcceptRole)
        confirm.setObjectName("primary")
        cancel.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class ConfirmUndoDialog(QDialog):
    def __init__(self, parent, filename: str, source_folder: str):
        super().__init__(parent)
        self.setWindowTitle("Отмена перемещения")
        self.resize(480, 210)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(12)
        layout.addWidget(_label(f"Вернуть «{filename}»?", "emptyTitle", wrap=True))
        layout.addWidget(_label(f"Файл вернётся в папку: {source_folder}", "muted", wrap=True))
        self.forget_checkbox = QCheckBox("Также забыть запомненную папку для этого файла")
        self.forget_checkbox.setChecked(True)
        self.forget_checkbox.setToolTip(
            "Если перенос был ошибочным, снимите запоминание, чтобы модель не предлагала эту папку снова."
        )
        layout.addWidget(self.forget_checkbox)
        layout.addStretch()
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("Отмена", QDialogButtonBox.ButtonRole.RejectRole)
        confirm = buttons.addButton("Вернуть файл", QDialogButtonBox.ButtonRole.AcceptRole)
        confirm.setObjectName("primary")
        cancel.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def forget_feedback(self) -> bool:
        return self.forget_checkbox.isChecked()


class MemoryManagerDialog(QDialog):
    """Inspect/delete learned feedback rules and prune or clear the local SQLite cache."""

    def __init__(self, parent, store: Store):
        super().__init__(parent)
        self.store = store
        self.changed = False
        self.entries: list[tuple[str, str, str]] = []
        self.setWindowTitle("Память и кэш")
        self.resize(700, 460)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(12)

        layout.addWidget(_label("Запомненные решения и локальный кэш", "emptyTitle"))
        layout.addWidget(_label(
            f"База данных: {store.path} (хранится только на этом компьютере).",
            "muted", wrap=True,
        ))

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Фрагмент документа", "Запомненная папка"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(44)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 1)

        feedback_row = QHBoxLayout()
        self.delete_rule = QPushButton("Забыть выбранное решение")
        self.delete_rule.setEnabled(False)
        self.delete_rule.clicked.connect(self._delete_selected)
        self.clear_all_rules = QPushButton("Забыть все решения")
        self.clear_all_rules.clicked.connect(self._clear_feedback)
        feedback_row.addWidget(self.delete_rule)
        feedback_row.addWidget(self.clear_all_rules)
        feedback_row.addStretch()
        layout.addLayout(feedback_row)

        cache_row = QHBoxLayout()
        prune_btn = QPushButton("Удалить устаревший кэш")
        prune_btn.setToolTip("Удалить из кэша записи о файлах, которых больше нет на диске.")
        prune_btn.clicked.connect(self._prune_cache)
        clear_cache_btn = QPushButton("Очистить весь кэш текстов и эмбеддингов")
        clear_cache_btn.setObjectName("danger")
        clear_cache_btn.clicked.connect(self._clear_cache)
        cache_row.addWidget(prune_btn)
        cache_row.addWidget(clear_cache_btn)
        cache_row.addStretch()
        layout.addLayout(cache_row)

        self.info = _label("", "muted", wrap=True)
        layout.addWidget(self.info)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.accept)
        layout.addWidget(buttons)

        self.table.itemSelectionChanged.connect(
            lambda: self.delete_rule.setEnabled(self.table.currentRow() >= 0)
        )
        self._reload()

    def _reload(self):
        self.entries = self.store.feedback_entries()
        self.table.setRowCount(len(self.entries))
        for row, (_, text, folder) in enumerate(self.entries):
            snippet = " ".join(text.split())[:100]
            s_item = QTableWidgetItem(snippet)
            s_item.setToolTip(text[:500])
            f_item = QTableWidgetItem(Path(folder).name)
            f_item.setToolTip(folder)
            self.table.setItem(row, 0, s_item)
            self.table.setItem(row, 1, f_item)
        self.delete_rule.setEnabled(False)
        self.clear_all_rules.setEnabled(bool(self.entries))
        self.info.setText(f"Запомненных решений: {len(self.entries)}.")

    def _delete_selected(self):
        row = self.table.currentRow()
        if 0 <= row < len(self.entries):
            digest = self.entries[row][0]
            if self.store.forget_feedback(digest):
                self.changed = True
                self._reload()

    def _clear_feedback(self):
        if QMessageBox.question(
            self, "Очистка решений", "Удалить все запомненные решения пользователя?",
            defaultButton=QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        removed = self.store.clear_feedback()
        if removed:
            self.changed = True
        self._reload()
        self.info.setText(f"Удалено решений: {removed}.")

    def _prune_cache(self):
        removed = self.store.prune_cache()
        self.info.setText(f"Удалено устаревших записей кэша: {removed}.")

    def _clear_cache(self):
        if QMessageBox.question(
            self, "Очистка кэша",
            "Удалить кэш текстов и эмбеддингов? При следующем анализе файлы будут прочитаны заново.",
            defaultButton=QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        removed = self.store.clear_cache()
        self.info.setText(f"Кэш очищен (удалено записей: {removed}).")
