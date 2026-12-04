"""Project storage diagnostics and explicitly selected migration backups."""

from functools import partial
from threading import Event

from PySide6.QtCore import QDateTime, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lodandsy.application.background_tasks import BackgroundTasks
from lodandsy.ui.icons import icon
from lodandsy.ui.theme import SPACE_SM, apply_role


def mib(size):
    return f"{size / 1024**2:,.2f}".replace(",", " ").replace(".", ",") + " МиБ"


class StoragePage(QWidget):
    def __init__(self, load_usage, delete_backups):
        super().__init__()
        self._load_usage = load_usage
        self._delete_backups = delete_backups
        self._tasks = BackgroundTasks(self, name="lodandsy-storage")
        self._stopped = Event()
        self._busy = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(SPACE_SM)
        summary = QFormLayout()
        self.values = {}
        for key, title in (
            ("world", "Игровой мир"),
            ("database", "База данных"),
            ("originals", "Оригиналы изображений"),
            ("cache", "Производный кеш карт"),
            ("backups", "Автоматические копии"),
        ):
            value = QLabel("—")
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.values[key] = value
            summary.addRow(title, value)
        layout.addLayout(summary)
        self.archives = QTreeWidget()
        self.archives.setAccessibleName("Автоматические резервные копии мира")
        self.archives.setRootIsDecorated(False)
        self.archives.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.archives.setHeaderLabels(("Дата", "Размер", "Формат", "Мир"))
        for column, width in enumerate((125, 86, 220, 100)):
            self.archives.setColumnWidth(column, width)
        self.archives.itemSelectionChanged.connect(self._buttons)
        layout.addWidget(self.archives, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        apply_role(self.status, "empty")
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.refresh_button = QPushButton("Обновить")
        self.refresh_button.clicked.connect(self.refresh)
        self.delete_button = QPushButton(icon("delete"), "Удалить выбранные…")
        apply_role(self.delete_button, "danger")
        self.delete_button.clicked.connect(self._confirm_delete)
        actions.addStretch(1)
        actions.addWidget(self.refresh_button)
        actions.addWidget(self.delete_button)
        layout.addLayout(actions)
        self._buttons()

    def _buttons(self):
        self.refresh_button.setEnabled(not self._busy)
        self.delete_button.setEnabled(not self._busy and bool(self.archives.selectedItems()))

    def refresh(self):
        if self._busy or self._stopped.is_set():
            return
        self._busy = True
        self._buttons()
        self.status.setText("Подсчёт объёма и проверка списка архивов…")
        self._tasks.run(partial(self._load_usage, self._stopped.is_set), self._render)

    def _render(self, usage, error):
        self._busy = False
        self.archives.clear()
        if error is not None:
            for value in self.values.values():
                value.setText("—")
            self.status.setText(error)
        else:
            self.values["world"].setText(mib(usage.world))
            self.values["database"].setText(mib(usage.database))
            self.values["originals"].setText(mib(usage.originals))
            self.values["cache"].setText(mib(usage.map_cache))
            total = sum(entry.size for entry in usage.backups)
            self.values["backups"].setText(f"{len(usage.backups)} · {mib(total)}")
            for entry in usage.backups:
                date = QDateTime.fromMSecsSinceEpoch(entry.modified_ns // 10**6)
                formats = f"{entry.formats} → {entry.target}"
                row = QTreeWidgetItem([
                    date.toLocalTime().toString("dd.MM.yyyy HH:mm"),
                    mib(entry.size), formats, entry.project_id,
                ])
                row.setData(0, Qt.ItemDataRole.UserRole, entry)
                row.setToolTip(0, str(entry.path))
                row.setToolTip(1, f"{entry.size} байт")
                source = " · Старый автоформат" if entry.legacy else ""
                row.setToolTip(2, f"{formats} · Ревизия {entry.revision}{source}")
                row.setToolTip(3, entry.project_id)
                self.archives.addTopLevelItem(row)
            self.status.setText(
                f"Пропущено архивов с нечитаемыми метаданными: {usage.unreadable}."
                if usage.unreadable else
                "Автоматические копии находятся рядом с папкой мира."
                if usage.backups else "Автоматических копий этого мира пока нет."
            )
        self._buttons()

    def _confirm_delete(self):
        selected = tuple(
            item.data(0, Qt.ItemDataRole.UserRole) for item in self.archives.selectedItems()
        )
        if self._busy or not selected:
            return
        total = mib(sum(entry.size for entry in selected))
        question = QMessageBox(
            QMessageBox.Icon.Warning, "Удалить выбранные архивы?",
            f"Будет удалено файлов: {len(selected)}. Общий размер {total}.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self,
        )
        question.setTextFormat(Qt.TextFormat.PlainText)
        question.setDefaultButton(QMessageBox.StandardButton.No)
        if any(entry.legacy for entry in selected):
            question.setInformativeText(
                "Старые архивы распознаются по служебному имени. Подтвердите удаление, "
                "если выбранные файлы были созданы автоматически."
            )
        question.setDetailedText("\n".join(str(entry.path) for entry in selected))
        if (question.exec() != QMessageBox.StandardButton.Yes or self._stopped.is_set()):
            return
        self._busy = True
        self._buttons()
        self.status.setText("Проверка выбранных архивов…")
        self._tasks.run(partial(self._delete_backups, selected), self._deleted)

    def _deleted(self, failures, error):
        self._busy = False
        if error or failures:
            message = error or "\n".join(failures)
            QMessageBox.warning(self, "Удаление резервных копий", message)
        self.refresh()

    def dispose(self):
        if not self._stopped.is_set():
            self._stopped.set()
            self._tasks.shutdown(wait=False)
