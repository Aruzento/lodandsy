from dataclasses import dataclass

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
)

from lodandsy.domain.card_schema import CARD_TYPES, CREATION_FIELDS, parse_field
from lodandsy.domain.currency import CurrencySystem
from lodandsy.domain.module_values import validate_title
from lodandsy.ui.game_labels import field_label
from lodandsy.ui.theme import apply_role


@dataclass(frozen=True, slots=True)
class CardCreation:
    title: str
    card_type: str
    player: bool = False
    fields: tuple[tuple[str, object], ...] = ()


class CardCreationDialog(QDialog):
    def __init__(self, parent=None, *, currency=None):
        super().__init__(parent)
        currency = CurrencySystem() if currency is None else currency
        self.creation = None
        self.setWindowTitle("Новая карточка")
        self.title_edit = QLineEdit(self)
        self.card_type = QComboBox(self)
        for definition in CARD_TYPES.values():
            self.card_type.addItem(definition.title, definition.id)
        self.form = QFormLayout(self)
        self.form.addRow("Название", self.title_edit)
        self.form.addRow("Тип", self.card_type)
        self.player = QCheckBox("Постоянный игрок — создать участника")
        self.form.addRow(self.player)
        self.initial_fields = {}
        for key in dict.fromkeys(key for fields in CREATION_FIELDS.values() for key in fields):
            editor = QLineEdit()
            editor.setObjectName("field_" + key)
            editor.setPlaceholderText("Не задано")
            editor.setAccessibleName(field_label(key))
            self.initial_fields[key] = editor
            self.form.addRow(
                "Стоимость, монет" if key == "cost" else field_label(key), editor,
            )
        self.denomination = QComboBox()
        self.denomination.setAccessibleName("Номинал стоимости")
        for coin in currency.denominations:
            self.denomination.addItem(f"{coin.name} ({coin.abbreviation})", coin.id)
        self.denomination.setCurrentIndex(self.denomination.findData(currency.base_id))
        self.form.addRow("Номинал", self.denomination)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        apply_role(self.notice, "error")
        self.form.addRow(self.notice)
        self.card_type.currentIndexChanged.connect(self._type_changed)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok.setText("Создать")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        self.ok.setEnabled(False)
        self.title_edit.textChanged.connect(lambda text: self.ok.setEnabled(bool(text.strip())))
        self.form.addRow(buttons)
        self._type_changed()

    def _type_changed(self):
        kind = self.card_type.currentData()
        allowed = CREATION_FIELDS.get(kind, ())
        participant = kind in {"character", "creature"}
        self.player.setEnabled(participant)
        if not participant:
            self.player.setChecked(False)
        for key, editor in self.initial_fields.items():
            self.form.setRowVisible(editor, key in allowed)
        self.form.setRowVisible(self.denomination, kind == "item")
        self.form.setRowVisible(self.notice, False)
        self.adjustSize()

    def accept(self):
        kind = self.card_type.currentData()
        editor = self.title_edit
        try:
            title = parse_field("title", validate_title(editor.text()))
            fields = []
            for key in CREATION_FIELDS.get(kind, ()):
                editor = self.initial_fields[key]
                raw = editor.text().strip()
                if raw:
                    if key == "cost":
                        raw = f"{raw}@{self.denomination.currentData()}"
                    fields.append((key, parse_field(key, raw)))
        except ValueError as error:
            self.notice.setText(str(error))
            self.form.setRowVisible(self.notice, True)
            editor.setFocus()
            editor.selectAll()
            self.adjustSize()
            return
        self.creation = CardCreation(title, kind, self.player.isChecked(), tuple(fields))
        super().accept()

    @classmethod
    def get_card(cls, parent, *, currency=None):
        dialog = cls(parent, currency=currency)
        creation = dialog.creation if dialog.exec() == QDialog.DialogCode.Accepted else None
        dialog.deleteLater()
        return creation
