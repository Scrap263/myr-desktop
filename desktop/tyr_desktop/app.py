"""Qt desktop application. All indexing and file operations run off the GUI thread."""
from __future__ import annotations

import html
import sys
import threading
import uuid
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .core import (
    CancelledError,
    Recommender,
    Store,
    move,
    scan,
    training_examples,
    undo,
)
from .dialogs import ConfirmMovesDialog, ConfirmUndoDialog, MemoryManagerDialog
from .styles import configure_style


class Worker(QObject):
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()
    progress = Signal(str)
    progress_value = Signal(int, int)

    def __init__(self, function, cancel_event: threading.Event):
        super().__init__()
        self.function = function
        self.cancel_event = cancel_event

    def run(self):
        try:
            result = self.function(self.progress.emit, self.progress_value.emit, self.cancel_event)
            self.finished.emit(result)
        except CancelledError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))


class Window(QMainWindow):
    def __init__(self, store=None):
        super().__init__()
        self.store = store or Store()
        self.store.recover()
        self.documents, self.results = [], []
        self.index = None
        self.busy = False
        self.completed_analysis = False
        self.history_rows = []
        self._cancel_event: threading.Event | None = None

        self.setWindowTitle("Tyr — Личный порядок")
        self.resize(1240, 840)
        self.setMinimumSize(980, 680)

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(26, 22, 26, 16)
        layout.setSpacing(16)

        layout.addLayout(self._build_header())

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.tabs.addTab(self._build_organize_tab(), "Разобрать файлы")
        self.tabs.addTab(self._build_search_tab(), "Найти документ")
        self.tabs.addTab(self._build_history_tab(), "История")

        layout.addLayout(self._build_status_bar())

        self.source.textChanged.connect(self.invalidate)
        self.semantic.toggled.connect(self.invalidate)
        self.shortcut_search = QShortcut(QKeySequence("Ctrl+F"), self)
        self.shortcut_search.activated.connect(self.focus_search)
        self.shortcut_refresh = QShortcut(QKeySequence("F5"), self)
        self.shortcut_refresh.activated.connect(
            lambda: self.start_analysis() if self.analyze.isEnabled() and not self.busy else None
        )
        self.toggle_settings(True)
        self.update_setup()
        self.refresh_history()

    def _build_header(self) -> QHBoxLayout:
        header = QHBoxLayout()
        branding = QVBoxLayout()
        title = QLabel("Личный порядок")
        title.setObjectName("title")
        branding.addWidget(title)
        subtitle = QLabel("Меньше поиска. Больше порядка в ваших документах.")
        subtitle.setObjectName("muted")
        branding.addWidget(subtitle)
        header.addLayout(branding)
        header.addStretch()
        badge = QLabel("Обработка на вашем компьютере")
        badge.setObjectName("badge")
        header.addWidget(badge)
        return header

    def _build_organize_tab(self) -> QWidget:
        organize = QWidget()
        body = QVBoxLayout(organize)
        body.setContentsMargins(18, 18, 18, 14)
        body.setSpacing(12)

        context = QHBoxLayout()
        self.context_label = QLabel()
        self.context_label.setObjectName("sectionTitle")
        context.addWidget(self.context_label, 1)
        self.memory_button = QPushButton("Память и кэш…")
        self.memory_button.setToolTip("Просмотр запомненных решений и очистка локального кэша")
        self.memory_button.clicked.connect(self.open_memory_manager)
        context.addWidget(self.memory_button)
        self.settings_button = QPushButton("Настроить папки")
        self.settings_button.setCheckable(True)
        self.settings_button.setChecked(True)
        self.settings_button.toggled.connect(self.toggle_settings)
        context.addWidget(self.settings_button)
        body.addLayout(context)

        body.addWidget(self._build_settings_panel())

        action_row = QHBoxLayout()
        self.summary = self.label("PDF, DOCX, TXT и Markdown · до 30 МБ на файл", "muted")
        self.summary.setWordWrap(True)
        action_row.addWidget(self.summary, 1)
        self.analyze = QPushButton("Анализировать файлы")
        self.analyze.setObjectName("primary")
        self.analyze.clicked.connect(self.start_analysis)
        self.analyze.setToolTip("Прочитать документы и предложить папки. Файлы пока остаются на месте.")
        action_row.addWidget(self.analyze)
        body.addLayout(action_row)

        self.results_stack = QStackedWidget()
        self.results_stack.addWidget(self._build_empty_state())
        self.results_stack.addWidget(self._build_results_page())
        body.addWidget(self.results_stack, 1)

        self.errors = QLabel("")
        self.errors.setObjectName("warning")
        self.errors.setWordWrap(True)
        self.errors.hide()
        body.addWidget(self.errors)

        footer = QHBoxLayout()
        selection_column = QVBoxLayout()
        self.selection_label = self.label("Файлы остаются на месте до подтверждения", "sectionTitle")
        selection_column.addWidget(self.selection_label)
        selection_column.addWidget(self.label(
            "Любое выполненное перемещение можно найти в истории и отменить.", "muted", wrap=True
        ))
        footer.addLayout(selection_column, 1)
        self.apply = QPushButton("Переместить выбранные")
        self.apply.setObjectName("primary")
        self.apply.setEnabled(False)
        self.apply.clicked.connect(self.apply_moves)
        footer.addWidget(self.apply)
        body.addLayout(footer)
        return organize

    def _build_settings_panel(self) -> QFrame:
        self.settings_panel = QFrame()
        self.settings_panel.setObjectName("settingsPanel")
        settings = QVBoxLayout(self.settings_panel)
        settings.setContentsMargins(16, 14, 16, 14)
        settings.setSpacing(14)

        columns = QHBoxLayout()
        columns.setSpacing(24)

        source_column = QVBoxLayout()
        source_column.setSpacing(10)
        source_column.addWidget(self.label("1. Откуда взять новые документы", "sectionTitle"))
        source_column.addWidget(self.label(
            "Например, папка «Загрузки». Вложенные папки не затрагиваются.", "muted", wrap=True
        ))
        self.source = QLineEdit(self.store.get("source", ""))
        self.source.setPlaceholderText("Выберите папку с файлами")
        self.source.setAccessibleName("Папка с новыми документами")
        source_column.addWidget(self.source)
        choose = QPushButton("Выбрать папку…")
        choose.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_DirOpenIcon))
        choose.clicked.connect(self.choose_source)
        source_column.addWidget(choose, 0, Qt.AlignmentFlag.AlignLeft)
        source_column.addStretch()
        columns.addLayout(source_column, 1)

        folder_column = QVBoxLayout()
        folder_column.setSpacing(10)
        folder_column.addWidget(self.label("2. Куда раскладывать", "sectionTitle"))
        folder_column.addWidget(self.label(
            "Добавьте тематические папки. Файлы в них помогут с выбором.", "muted", wrap=True
        ))
        destination_row = QHBoxLayout()
        self.folders = QListWidget()
        self.folders.setAccessibleName("Папки назначения")
        self.folders.setFixedHeight(90)
        for path in self.store.get("folders", []):
            self.add_folder_item(path)
        destination_row.addWidget(self.folders, 1)
        folder_actions = QVBoxLayout()
        add = QPushButton("Добавить…")
        add.clicked.connect(self.add_folder)
        self.remove = QPushButton("Убрать")
        self.remove.clicked.connect(self.remove_folder)
        self.remove.setEnabled(False)
        self.folders.currentRowChanged.connect(lambda row: self.remove.setEnabled(row >= 0))
        folder_actions.addWidget(add)
        folder_actions.addWidget(self.remove)
        folder_actions.addStretch()
        destination_row.addLayout(folder_actions)
        folder_column.addLayout(destination_row)
        columns.addLayout(folder_column, 1)
        settings.addLayout(columns)

        self.semantic = QCheckBox("Искать по смыслу, даже если слова отличаются")
        self.semantic.setToolTip(
            "Локальная модель E5 с кэшем эмбеддингов и чтением по фрагментам. "
            "При первом включении скачиваются веса; тексты остаются на компьютере."
        )
        if find_spec("sentence_transformers") is None:
            self.semantic.setEnabled(False)
            self.semantic.setToolTip("Для модели E5 установите приложение из исходников с дополнением semantic.")
        settings.addWidget(self.semantic)
        return self.settings_panel

    def _build_empty_state(self) -> QWidget:
        self.empty = QWidget()
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setContentsMargins(30, 20, 30, 20)
        empty_layout.addStretch()
        self.empty_title = self.label("Начните с двух папок", "emptyTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_text = self.label(
            "Выберите источник и хотя бы одну папку назначения.\n"
            "Мы предложим, куда положить файлы, а решение останется за вами.",
            "muted", wrap=True,
        )
        self.empty_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(self.empty_text)
        empty_layout.addSpacing(14)
        empty_layout.addWidget(
            self.label("1. Выберите папки     2. Проверьте предложения     3. Подтвердите перенос", "muted"),
            0, Qt.AlignmentFlag.AlignHCenter,
        )
        empty_layout.addStretch()
        return self.empty

    def _build_results_page(self) -> QWidget:
        results_page = QWidget()
        results_layout = QVBoxLayout(results_page)
        results_layout.setContentsMargins(0, 0, 0, 0)

        toolbar = QHBoxLayout()
        self.filter_text = QLineEdit()
        self.filter_text.setPlaceholderText("Найти файл в списке…")
        self.filter_text.setClearButtonEnabled(True)
        self.filter_text.setAccessibleName("Поиск по названиям файлов")
        self.filter_text.textChanged.connect(self.filter_rows)
        self.review_filter = QComboBox()
        self.review_filter.addItems(["Все файлы", "Нужен мой выбор", "Есть предложение"])
        self.review_filter.setAccessibleName("Фильтр по состоянию предложения")
        self.review_filter.currentIndexChanged.connect(self.filter_rows)
        self.select_visible = QPushButton("Выбрать видимые")
        self.select_visible.clicked.connect(self.select_visible_rows)
        clear = QPushButton("Снять выбор")
        clear.clicked.connect(self.clear_selection)
        toolbar.addWidget(self.filter_text, 1)
        toolbar.addWidget(self.review_filter)
        toolbar.addWidget(self.select_visible)
        toolbar.addWidget(clear)
        results_layout.addLayout(toolbar)

        split = QSplitter(Qt.Orientation.Horizontal)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["", "Документ", "Куда переместить", "Сходство", "Состояние"])
        self.table.setColumnHidden(3, True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 38)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(50)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self.show_evidence)
        self.table.itemChanged.connect(self.update_selection)
        self.table.setAccessibleName("Предложения папок для новых документов")
        split.addWidget(self.table)

        detail = QFrame()
        detail.setObjectName("detailPanel")
        detail.setMinimumWidth(270)
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(16, 14, 16, 14)
        self.detail_title = self.label("О документе", "sectionTitle")
        self.detail_title.setWordWrap(True)
        detail_layout.addWidget(self.detail_title)
        self.evidence = QTextEdit()
        self.evidence.setReadOnly(True)
        self.evidence.setAccessibleName("Основания рекомендации и текст документа")
        self.evidence.setPlaceholderText("Выберите файл слева, чтобы увидеть похожие документы и начало текста.")
        detail_layout.addWidget(self.evidence, 1)
        self.open_file = QPushButton("Открыть документ")
        self.open_file.setEnabled(False)
        self.open_file.clicked.connect(self.open_selected)
        detail_layout.addWidget(self.open_file)
        split.addWidget(detail)
        split.setSizes([740, 310])
        split.setCollapsible(0, False)
        split.setCollapsible(1, False)
        results_layout.addWidget(split, 1)
        return results_page

    def _build_search_tab(self) -> QWidget:
        search_page = QWidget()
        search_layout = QVBoxLayout(search_page)
        search_layout.setContentsMargins(22, 22, 22, 22)
        search_layout.addWidget(self.label("Найдите документ, а не его имя", "emptyTitle"))
        self.search_hint = self.label(
            "Сначала проанализируйте выбранные папки на вкладке «Разобрать файлы».", "muted", wrap=True
        )
        search_layout.addWidget(self.search_hint)
        search_row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("Например: билет на поезд или соединение таблиц SQL")
        self.query.setAccessibleName("Запрос для поиска документов")
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.search)
        self.search_button = QPushButton("Найти")
        self.search_button.setObjectName("primary")
        self.search_button.clicked.connect(self.search)
        self.search_button.setEnabled(False)
        search_row.addWidget(self.query)
        search_row.addWidget(self.search_button)
        search_layout.addLayout(search_row)
        self.search_results = QListWidget()
        self.search_results.setSpacing(5)
        self.search_results.setWordWrap(True)
        self.search_results.itemActivated.connect(
            lambda item: self.open_path(item.data(Qt.ItemDataRole.UserRole))
        )
        search_layout.addWidget(self.search_results)
        return search_page

    def _build_history_tab(self) -> QWidget:
        history_page = QWidget()
        history_layout = QVBoxLayout(history_page)
        history_layout.setContentsMargins(22, 22, 22, 22)
        history_layout.addWidget(self.label("Всё можно проверить", "emptyTitle"))
        self.history_hint = self.label(
            "Здесь появятся выполненные перемещения. Можно вернуть файл в исходную папку.",
            "muted", wrap=True,
        )
        history_layout.addWidget(self.history_hint)
        self.history = QTableWidget(0, 4)
        self.history.setHorizontalHeaderLabels(["Когда", "Документ", "Папка назначения", "Состояние"])
        self.history.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.history.verticalHeader().hide()
        self.history.verticalHeader().setDefaultSectionSize(48)
        self.history.setShowGrid(False)
        self.history.setAlternatingRowColors(True)
        self.history.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.history.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.history.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        history_layout.addWidget(self.history)
        self.undo_button = QPushButton("Вернуть выбранный файл")
        self.undo_button.setEnabled(False)
        self.undo_button.clicked.connect(self.undo_selected)
        self.history.itemSelectionChanged.connect(self.history_selection)
        history_layout.addWidget(self.undo_button, 0, Qt.AlignmentFlag.AlignRight)
        return history_page

    def _build_status_bar(self) -> QHBoxLayout:
        status_row = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedWidth(130)
        self.progress.setFixedHeight(8)
        self.progress.setTextVisible(False)
        self.progress.hide()
        status_row.addWidget(self.progress)
        self.status = self.label("Ничего не перемещается без вашего подтверждения.", "muted", wrap=True)
        status_row.addWidget(self.status, 1)
        self.cancel_button = QPushButton("Отменить")
        self.cancel_button.setObjectName("danger")
        self.cancel_button.clicked.connect(self.cancel_task)
        self.cancel_button.hide()
        status_row.addWidget(self.cancel_button)
        return status_row

    @staticmethod
    def label(text, name, wrap=False):
        label = QLabel(text)
        label.setObjectName(name)
        label.setWordWrap(wrap)
        return label

    def add_folder_item(self, path):
        item = QListWidgetItem(Path(path).name)
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setToolTip(path)
        self.folders.addItem(item)

    def toggle_settings(self, visible):
        if hasattr(self, "settings_panel"):
            self.settings_panel.setVisible(visible)
        self.settings_button.setText("Свернуть настройки" if visible else "Настроить папки")

    def open_memory_manager(self):
        if self.busy:
            return
        dialog = MemoryManagerDialog(self, self.store)
        dialog.exec()
        if dialog.changed:
            self.status.setText("Память решений обновлена. Нажмите «Обновить список», чтобы пересчитать предложения.")

    def update_setup(self):
        source = self.source.text().strip()
        ready = bool(source and Path(source).expanduser().is_dir() and self.folder_paths())
        self.analyze.setEnabled(ready)
        self.context_label.setText(
            f"{Path(source).name}  ·  папок назначения: {self.folders.count()}"
            if source else "Выберите, с чего начать"
        )
        self.context_label.setToolTip(source)
        if ready:
            self.empty_title.setText("Всё готово к разбору")
            self.empty_text.setText(
                "Нажмите «Анализировать файлы». Сначала мы покажем предложения.\n"
                "Ничего не переместится автоматически."
            )
        else:
            self.empty_title.setText("Начните с двух папок")
            self.empty_text.setText(
                "Выберите папку новых файлов и хотя бы одну папку назначения.\n"
                "Уже разложенные документы послужат примерами."
            )

    def focus_search(self):
        if self.busy:
            return
        self.tabs.setCurrentIndex(1)
        self.query.setFocus()

    def open_selected(self):
        row = self.table.currentRow()
        if 0 <= row < len(self.documents):
            self.open_path(self.documents[row].path)

    def filter_rows(self, *_):
        query = self.filter_text.text().casefold()
        mode = self.review_filter.currentIndex()
        for row, (doc, result) in enumerate(zip(self.documents, self.results)):
            visible = query in Path(doc.path).name.casefold()
            visible &= mode == 0 or (mode == 1 and result["review"]) or (mode == 2 and not result["review"])
            self.table.setRowHidden(row, not visible)
        self.update_selection()

    def select_visible_rows(self):
        for row in range(self.table.rowCount()):
            if not self.table.isRowHidden(row) and self.table.cellWidget(row, 2).currentData():
                self.table.item(row, 0).setCheckState(Qt.CheckState.Checked)
        self.update_selection()

    def clear_selection(self):
        for row in range(self.table.rowCount()):
            self.table.item(row, 0).setCheckState(Qt.CheckState.Unchecked)
        self.update_selection()

    def update_selection(self, *_):
        selected = 0
        hidden = 0
        missing = 0
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            combo = self.table.cellWidget(row, 2)
            if item and item.checkState() == Qt.CheckState.Checked:
                selected += 1
                hidden += self.table.isRowHidden(row)
                missing += not combo or not combo.currentData()
        suffix = f" · скрыто фильтром: {hidden}" if hidden else ""
        self.selection_label.setText(
            (f"Выбрано файлов: {selected}" + suffix)
            if selected else "Выберите файлы, которые хотите разложить"
        )
        if missing:
            self.selection_label.setText(f"Для {missing} выбранных файлов нужно указать папку")
        self.apply.setText(f"Переместить ({selected})" if selected else "Переместить выбранные")
        self.apply.setEnabled(selected > 0 and not missing and not self.busy)

    def _row_for_combo(self, combo: QComboBox) -> int:
        for row in range(self.table.rowCount()):
            if self.table.cellWidget(row, 2) is combo:
                return row
        return -1

    def folder_changed(self, row: int):
        if row < 0 or row >= self.table.rowCount():
            return
        combo = self.table.cellWidget(row, 2)
        self.table.item(row, 0).setCheckState(
            Qt.CheckState.Checked if combo and combo.currentData() else Qt.CheckState.Unchecked
        )
        self.update_selection()

    def history_selection(self):
        row = self.history.currentRow()
        self.undo_button.setEnabled(
            0 <= row < len(self.history_rows) and self.history_rows[row][5] == "done" and not self.busy
        )

    def invalidate(self, *_):
        self.completed_analysis = False
        self.documents, self.results, self.index = [], [], None
        self.table.setRowCount(0)
        self.search_results.clear()
        self.evidence.clear()
        self.errors.clear()
        self.errors.hide()
        self.results_stack.setCurrentIndex(0)
        self.update_setup()
        self.update_selection()
        self.open_file.setEnabled(False)
        self.search_button.setEnabled(False)
        self.summary.setText("PDF, DOCX, TXT и Markdown · до 30 МБ на файл")
        self.analyze.setText("Анализировать файлы")
        self.search_hint.setText("Сначала выполните анализ на вкладке «Разобрать файлы».")
        self.status.setText("Настройки изменились. Нажмите «Анализировать файлы».")

    def folder_paths(self):
        return [
            self.folders.item(i).data(Qt.ItemDataRole.UserRole) or self.folders.item(i).text()
            for i in range(self.folders.count())
        ]

    def choose_source(self):
        path = QFileDialog.getExistingDirectory(self, "Папка с новыми документами", self.source.text())
        if path:
            self.source.setText(path)

    def add_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Выберите одну тематическую папку")
        if not path:
            return
        resolved = str(Path(path).resolve())
        existing = {str(Path(p).resolve()) for p in self.folder_paths()}
        if resolved not in existing:
            self.add_folder_item(resolved)
            self.invalidate()

    def remove_folder(self):
        row = self.folders.currentRow()
        if row >= 0:
            self.folders.takeItem(row)
            self.invalidate()

    def _update_progress_bar(self, current: int, total: int):
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(min(current, total))
        else:
            self.progress.setRange(0, 0)

    def cancel_task(self):
        if self._cancel_event is not None and not self._cancel_event.is_set():
            self._cancel_event.set()
            self.cancel_button.setEnabled(False)
            self.status.setText("Отменяю операцию…")

    def task(self, function, callback):
        if self.busy:
            return
        self.busy = True
        self._cancel_event = threading.Event()
        self.tabs.setEnabled(False)
        self.progress.setRange(0, 0)
        self.progress.show()
        self.cancel_button.setEnabled(True)
        self.cancel_button.show()

        self.thread = QThread(self)
        self.worker = Worker(function, self._cancel_event)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(self.status.setText)
        self.worker.progress_value.connect(self._update_progress_bar)
        self.worker.finished.connect(callback)
        self.worker.failed.connect(self.failure)
        self.worker.cancelled.connect(self.task_cancelled)
        self.worker.finished.connect(self.thread.quit)
        self.worker.failed.connect(self.thread.quit)
        self.worker.cancelled.connect(self.thread.quit)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.failed.connect(self.worker.deleteLater)
        self.worker.cancelled.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.finished)
        self.thread.finished.connect(self.thread.deleteLater)
        self.thread.start()

    def finished(self):
        self.busy = False
        self._cancel_event = None
        self.tabs.setEnabled(True)
        self.progress.hide()
        self.cancel_button.hide()
        self.update_selection()
        self.history_selection()

    def task_cancelled(self):
        self.status.setText("Операция отменена пользователем.")

    def failure(self, message):
        self.status.setText("Не удалось завершить: " + message)
        QMessageBox.warning(self, "Проверка", message)

    def start_analysis(self):
        source = Path(self.source.text()).expanduser()
        folders = self.folder_paths()
        if not self.source.text().strip() or not source.is_dir() or not folders:
            return self.failure("Выберите существующий источник и хотя бы одну папку назначения")
        source = source.resolve()
        resolved = [Path(p).resolve() for p in folders]
        if any(not p.is_dir() for p in resolved):
            return self.failure("Одна из папок назначения недоступна")
        all_paths = [source] + resolved
        if any(
            a == b or a in b.parents or b in a.parents
            for i, a in enumerate(all_paths) for b in all_paths[i + 1:]
        ):
            return self.failure("Источник и папки назначения должны быть отдельными, не вложенными друг в друга")
        folders = [str(p) for p in resolved]
        self.store.set("source", str(source))
        self.store.set("folders", folders)
        semantic = self.semantic.isChecked()
        self.status.setText("Читаю документы…")

        def analyze(progress, progress_value, cancel_event):
            examples, errors = [], []
            for folder in folders:
                folder_name = Path(folder).name
                progress(f"Индексирую: {folder_name}")
                docs, issues = scan(
                    self.store, Path(folder), recursive=True, label=folder,
                    cancel_event=cancel_event,
                    progress_cb=lambda cur, tot, _p, fn=folder_name: (
                        progress_value(cur, tot),
                        progress(f"Индексирую {fn}: {cur}/{tot}"),
                    ),
                )
                examples.extend(docs)
                errors.extend(issues)
            if cancel_event.is_set():
                raise CancelledError()
            # One content hash = one training example; explicit feedback takes precedence.
            unique = training_examples(examples, self.store.examples(folders))
            progress("Читаю новые файлы…")
            docs, issues = scan(
                self.store, source, cancel_event=cancel_event,
                progress_cb=lambda cur, tot, _p: (
                    progress_value(cur, tot),
                    progress(f"Читаю новые файлы: {cur}/{tot}"),
                ),
            )
            errors.extend(issues)
            if cancel_event.is_set():
                raise CancelledError()
            progress_value(0, 0)
            progress("Вычисляю рекомендации…")
            model = Recommender(unique, semantic, store=self.store)
            results = model.recommend_batch(docs)
            search_docs = [d for d in examples if Path(d.path).is_file()] + docs
            # Reuse cached embeddings/vectors so E5 never encodes the corpus twice.
            search_model = Recommender(
                search_docs, semantic, store=self.store, vector_cache=model.vector_cache
            )
            return docs, results, errors, search_model, folders

        self.task(analyze, self.analysis_ready)

    def analysis_ready(self, result):
        self.documents, self.results, errors, self.index, folders = result
        self.completed_analysis = True
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.documents))
        for row, (doc, recommendation) in enumerate(zip(self.documents, self.results)):
            check = QTableWidgetItem()
            check.setFlags(
                Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable
            )
            check.setCheckState(Qt.CheckState.Unchecked)
            check.setToolTip("Выбрать для перемещения")
            check.setData(Qt.ItemDataRole.AccessibleTextRole, "Выбрать " + Path(doc.path).name)
            self.table.setItem(row, 0, check)
            self.table.setItem(row, 1, QTableWidgetItem(Path(doc.path).name))
            self.table.item(row, 1).setToolTip(doc.path)
            combo = QComboBox()
            combo.addItem("Выберите папку…", "")
            combo.setAccessibleName("Папка для " + Path(doc.path).name)
            for folder in folders:
                name = Path(folder).name
                if sum(Path(f).name == name for f in folders) > 1:
                    name = f"{Path(folder).parent.name} / {name}"
                combo.addItem(name, folder)
                combo.setItemData(combo.count() - 1, folder, Qt.ItemDataRole.ToolTipRole)
            if recommendation["folder"] and not recommendation["review"]:
                idx = combo.findData(recommendation["folder"])
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            self.table.setCellWidget(row, 2, combo)
            combo.activated.connect(lambda _, c=combo: self.folder_changed(self._row_for_combo(c)))
            self.table.setItem(row, 3, QTableWidgetItem(f'{recommendation["score"]:.3f}'))
            state = QTableWidgetItem("Нужен выбор" if recommendation["review"] else "Предложение")
            state.setForeground(QColor("#945400" if recommendation["review"] else "#24765a"))
            self.table.setItem(row, 4, state)
        self.table.blockSignals(False)
        self.errors.setText(f"Не удалось прочитать {len(errors)} файлов:\n" + "\n".join(errors[:5]))
        self.errors.setToolTip("\n".join(errors))
        self.errors.setVisible(bool(errors))
        needs_review = sum(r["review"] for r in self.results)
        self.summary.setText(
            f"Файлов: {len(self.documents)}   ·   С предложением: {len(self.documents) - needs_review}"
            f"   ·   Нужен выбор: {needs_review}"
        )
        self.results_stack.setCurrentIndex(1 if self.documents else 0)
        self.settings_button.setChecked(False)
        self.analyze.setText("Обновить список")
        if not self.documents:
            self.empty_title.setText("Пока нечего разбирать")
            self.empty_text.setText(
                "В этой папке не найдено доступных документов.\n"
                "Поддерживаются PDF с текстом, DOCX, TXT и Markdown. Сканы пока пропускаются."
            )
        self.filter_text.clear()
        self.review_filter.setCurrentIndex(0)
        self.filter_rows()
        self.search_button.setEnabled(True)
        self.search_hint.setText(
            "Ищем по содержимому выбранных папок. Enter или двойной щелчок открывает найденный документ."
        )
        self.evidence.setPlainText(
            "Все предложения требуют вашего подтверждения. Измените папку при необходимости и отметьте файлы."
        )
        self.status.setText(
            f"Готово: {len(self.documents)} документов. Новое подтверждённое решение учитывается при следующем анализе."
        )
        self.refresh_history()
        if self.documents:
            self.table.selectRow(0)

    def show_evidence(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self.documents):
            return
        doc, result = self.documents[row], self.results[row]
        self.detail_title.setText(Path(doc.path).name)
        self.open_file.setEnabled(Path(doc.path).is_file())
        e = html.escape
        title = "Нужно ваше решение" if result["review"] else "Почему эта папка"
        explanation = (
            "Убедительного совпадения нет. Выберите папку вручную или оставьте файл на месте."
            if result["review"] else "В этой папке найдены документы с похожим содержимым."
        )
        content = f"<h3>{title}</h3><p>{explanation}</p>"
        if result["folder"]:
            content += (
                f"<p><b>{e(Path(result['folder']).name)}</b><br>"
                f"<span style='color:#64748b'>{e(result['folder'])}</span></p>"
            )
        content += "<h4>Похожие документы</h4>"
        content += "".join(
            f"<p>{e(Path(ex.path).name)}<br><span style='color:#64748b'>Сходство {score:.2f}</span></p>"
            for score, ex in result["examples"]
        )
        if not result["examples"]:
            content += "<p>Примеров пока нет. Ваш выбор станет первым.</p>"
        content += "<p style='color:#64748b'>Сходство — не вероятность правильного ответа.</p><hr><h4>Начало документа</h4>"
        content += f"<p>{e(doc.text[:2500]).replace(chr(10), '<br>')}</p>"
        self.evidence.setHtml(content)

    def apply_moves(self):
        selected = [
            (doc, self.table.cellWidget(i, 2).currentData())
            for i, doc in enumerate(self.documents)
            if self.table.item(i, 0).checkState() == Qt.CheckState.Checked
        ]
        selected = [(doc, folder) for doc, folder in selected if folder]
        if not selected:
            return self.failure("Отметьте файлы и выберите для них папки")

        dialog = ConfirmMovesDialog(self, selected)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        def apply(progress, progress_value, cancel_event):
            batch, errors, moved = str(uuid.uuid4()), [], {}
            total = len(selected)
            for idx, (doc, folder) in enumerate(selected, start=1):
                if cancel_event.is_set():
                    break
                progress_value(idx, total)
                progress(f"Перемещаю ({idx}/{total}): {Path(doc.path).name}")
                try:
                    destination = move(self.store, doc, folder, batch)
                    moved[doc.path] = str(destination)
                except Exception as exc:
                    errors.append(f"{Path(doc.path).name}: {exc}")
            return moved, errors

        self.task(apply, self.moves_ready)

    def moves_ready(self, result):
        moved, errors = result
        moved_map = moved if isinstance(moved, dict) else {p: p for p in moved}
        self.table.blockSignals(True)
        for row in reversed(range(len(self.documents))):
            if self.documents[row].path in moved_map:
                self.table.removeRow(row)
                del self.documents[row]
                del self.results[row]
        self.table.blockSignals(False)

        if self.index is not None and hasattr(self.index, "update_document_path"):
            for old_path, new_path in moved_map.items():
                self.index.update_document_path(old_path, new_path)
            self.search_results.clear()
            self.search_hint.setText("Пути в поиске обновлены. Введите запрос, чтобы найти документы.")
        else:
            self.index = None
            self.search_results.clear()
            self.search_button.setEnabled(False)
            self.search_hint.setText("Файлы переместились. Обновите список на первой вкладке, чтобы снова искать.")

        self.evidence.clear()
        self.open_file.setEnabled(False)
        self.status.setText(
            f"Перемещено: {len(moved_map)}. Осталось в списке: {len(self.documents)}. Отмена доступна в «Истории»."
        )
        self.errors.setText("\n".join(errors))
        self.errors.setVisible(bool(errors))
        self.summary.setText(f"Осталось разобрать: {len(self.documents)}")
        self.refresh_history()
        self.update_selection()
        self.filter_rows()
        if not self.documents:
            self.results_stack.setCurrentIndex(0)
            self.empty_title.setText("Готово. Документы на своих местах")
            self.empty_text.setText(
                "Все файлы из списка разобраны.\nДобавьте новые документы и нажмите «Обновить список»."
            )
        elif self.table.rowCount():
            self.table.selectRow(0)

    def refresh_history(self):
        self.history_rows = self.store.history()
        self.history.setRowCount(len(self.history_rows))
        labels = {
            "done": "Перемещён",
            "undone": "Отменён",
            "needs_review": "Нужна ручная проверка",
            "cancelled": "Не выполнен",
            "planned": "В процессе",
            "undoing": "Отмена в процессе",
        }
        for row, (_, _, source, destination, _, status, created) in enumerate(self.history_rows):
            try:
                local = (
                    datetime.fromisoformat(created)
                    .replace(tzinfo=timezone.utc)
                    .astimezone()
                    .strftime("%d.%m.%Y %H:%M")
                )
            except (TypeError, ValueError):
                local = str(created or "")
            for col, value in enumerate([
                local, Path(source).name, Path(destination).parent.name, labels.get(status, status)
            ]):
                item = QTableWidgetItem(value)
                item.setToolTip(source if col == 1 else destination if col == 2 else value)
                self.history.setItem(row, col, item)
        self.history_hint.setText(
            "Выберите выполненное перемещение, чтобы вернуть файл. Полные пути — в подсказках при наведении."
            if self.history_rows
            else "Здесь пока пусто. После первого перемещения появится запись, которую можно отменить."
        )
        self.history.setVisible(bool(self.history_rows))
        self.history_selection()

    def undo_selected(self):
        row = self.history.currentRow()
        if row < 0 or row >= len(self.history_rows):
            return
        operation, _, source, _, _, _, _ = self.history_rows[row]
        dialog = ConfirmUndoDialog(self, Path(source).name, str(Path(source).parent))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        forget = dialog.forget_feedback

        def restore(progress, _progress_value, _cancel_event):
            progress("Возвращаю файл…")
            undo(self.store, operation, forget_feedback=forget)
            return forget

        self.task(restore, self.undo_ready)

    def undo_ready(self, forgot=False):
        self.invalidate()
        self.refresh_history()
        if forgot:
            self.status.setText("Файл возвращён, запомненная папка удалена из обучения.")
        else:
            self.status.setText(
                "Файл возвращён. Подтверждённая категория сохранена; отмена перемещения не отменяет обучение."
            )

    def search(self):
        if self.index is None or not self.query.text().strip():
            return self.failure("Сначала выполните анализ, затем введите запрос")
        index, query = self.index, self.query.text()
        self.task(lambda _progress, _pv, _ce: index.search(query), self.search_ready)

    def search_ready(self, results):
        self.search_results.clear()
        for _score, doc in results:
            self.search_results.addItem(f"{Path(doc.path).name}\n{Path(doc.path).parent}")
            self.search_results.item(self.search_results.count() - 1).setData(
                Qt.ItemDataRole.UserRole, doc.path
            )
        self.search_hint.setText(
            f"Найдено документов: {len(results)}. Enter или двойной щелчок — открыть."
            if results
            else "Ничего не найдено. Попробуйте другую формулировку или несколько слов из документа."
        )
        self.status.setText(f"Поиск завершён: {len(results)} результатов.")

    def open_path(self, path):
        if Path(path).is_file():
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
                self.failure("Не удалось открыть документ. Проверьте приложение для этого типа файлов.")
        else:
            self.failure("Файл больше не находится по этому пути. Обновите список документов.")

    def closeEvent(self, event):
        if self.busy:
            self.cancel_task()
            self.status.setText("Отменяю текущую операцию перед закрытием…")
            event.ignore()
        else:
            event.accept()


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, help="Отдельная база данных, например для демонстрации")
    args = parser.parse_args()
    app = QApplication(sys.argv)
    app.setApplicationName("Tyr Desktop")
    configure_style(app)
    window = Window(Store(args.state))
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
