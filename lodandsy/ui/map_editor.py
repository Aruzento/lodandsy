"""A map construction surface sharing the viewer's domain/session/tiles, never a second map."""

from dataclasses import dataclass, replace

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QAction, QTransform
from PySide6.QtWidgets import (
    QButtonGroup,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QScrollArea,
    QSplitter,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from lodandsy.domain.map_document import PlacedAssetObject
from lodandsy.ui.icons import icon
from lodandsy.ui.map_annotations import RasterObjectItem
from lodandsy.ui.map_library import ObjectLibraryModel
from lodandsy.ui.map_vectors import (
    TRANSFORM_KEYS,
    anchored_resize,
    paint_transform_handles,
    rotation_for_drag,
    transform_handle,
)
from lodandsy.ui.map_widget import MapView, MapWidget


@dataclass(frozen=True)
class RasterTransform:
    item: RasterObjectItem
    before: PlacedAssetObject
    mode: str
    start: QPointF
    rect: QRectF
    matrix: QTransform
    corner: QPointF | None

    def candidate(self, point, modifiers):
        before = self.before
        delta = point - self.start
        if delta.isNull():
            return before
        if self.mode == "move":
            return replace(before, x=max(0, min(1e9, before.x + delta.x())),
                           y=max(0, min(1e9, before.y + delta.y())))
        if self.mode == "resize":
            x, y, sx, sy = anchored_resize(
                self.rect, self.matrix, self.corner, delta, modifiers, 1e9, 1e9,
            )
            return replace(before, x=x, y=y, width=before.width * sx, height=before.height * sy)
        pivot = self.rect.center()
        center = self.matrix.map(pivot)
        angle = rotation_for_drag(before.rotation, center, self.start, point, modifiers)
        origin = center - QTransform().rotate(angle).map(pivot)
        return replace(
            before, x=max(0, min(1e9, origin.x())), y=max(0, min(1e9, origin.y())),
            rotation=angle,
        )


class MapEditorView(MapView):
    object_action = Signal(str, str)
    object_transformed = Signal(object, object)
    object_preview_changed = Signal()
    transform_rejected = Signal(str)

    def __init__(self):
        super().__init__("editor")
        self._gesture = None
        self._cursor = None
        self.object_actions = {}
        for command, name, shortcut, glyph in (
            ("properties", "Размер, поворот и порядок…", "", None),
            ("copy", "Копировать объект", "Ctrl+C", "copy"),
            ("paste", "Вставить объект", "Ctrl+V", None),
            ("duplicate", "Дублировать объект", "Ctrl+D", "copy"),
            ("delete", "Удалить объект", "Delete", "delete"),
        ):
            action = QAction(name, self)
            if glyph:
                action.setIcon(icon(glyph))
            if shortcut:
                action.setShortcut(shortcut)
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.triggered.connect(lambda _, name=command: self._object_command(name))
            self.addAction(action)
            self.object_actions[command] = action
        self.scene().selectionChanged.connect(self._update_selection)
        self.model_changed.connect(self._cancel_stale_transform)
        self.tool_changed.connect(self._cancel_transform)
        self._update_selection()

    def selected_object(self):
        return next((item for item in self.scene().selectedItems()
                     if isinstance(item, RasterObjectItem) and item.isVisible()), None)

    def select_object(self, key):
        item = self._objects.get(key)
        if item is not None and item is self.selected_object():
            return
        self.scene().clearSelection()
        if item is not None and item.isVisible():
            item.setSelected(True)

    def _update_selection(self):
        self._cancel_stale_transform()
        selected = self.selected_object() is not None
        for key, action in self.object_actions.items():
            action.setEnabled(key == "paste" or selected)
        self.viewport().update()

    def _object_at(self, position):
        return next((item for item in self.items(position.toPoint())
                     if isinstance(item, RasterObjectItem)), None)

    def _object_command(self, action):
        if self._gesture is None:
            item = self.selected_object()
            self.object_action.emit(item.value.id if item else "", action)

    def contextMenuEvent(self, event):
        item = self._object_at(QPointF(event.pos()))
        if item is None:
            super().contextMenuEvent(event)
            return
        self._cancel_transform()
        self.select_object(item.value.id)
        menu = QMenu(self)
        menu.addActions(list(self.object_actions.values()))
        menu.exec(event.globalPos())
        menu.deleteLater()
        event.accept()

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if self.tool == "select" and (item := self.selected_object()) is not None:
            paint_transform_handles(painter, self, item)

    def mousePressEvent(self, event):
        if (self.tool != "select" or self._background is None
                or event.button() != Qt.MouseButton.LeftButton):
            super().mousePressEvent(event)
            return
        self.setFocus()
        item = self.selected_object()
        handle = transform_handle(self, item, event.position()) if item is not None else None
        if handle is None:
            item = self._object_at(event.position())
            self.select_object(item.value.id if item is not None else None)
        if item is not None:
            mode, corner = handle or ("move", None)
            self._cursor = self._scene_point(event)
            self._gesture = RasterTransform(
                item, item.value, mode, self._cursor, item.boundingRect(),
                item.sceneTransform(), corner,
            )
        event.accept()

    def mouseMoveEvent(self, event):
        if self._gesture is not None:
            self._cursor = self._scene_point(event)
            self._preview_transform(event.modifiers())
            event.accept()
            return
        if self.tool == "select":
            item = self.selected_object()
            hover = item is not None and transform_handle(self, item, event.position())
            self.viewport().setCursor(
                Qt.CursorShape.CrossCursor if hover else Qt.CursorShape.ArrowCursor,
            )
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._gesture is None or event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        gesture = self._gesture
        self._cursor = self._scene_point(event)
        value = self._preview_transform(event.modifiers(), report_error=True)
        self._cancel_transform()
        if value is not None and value != gesture.before:
            self.object_transformed.emit(gesture.before, value)
        event.accept()

    def keyPressEvent(self, event):
        if self._gesture is not None:
            if event.key() == Qt.Key.Key_Escape:
                self._cancel_transform()
                event.accept()
                return
            if (modifier := TRANSFORM_KEYS.get(event.key())) is not None:
                self._preview_transform(event.modifiers() | modifier)
                event.accept()
                return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if self._gesture is not None and (modifier := TRANSFORM_KEYS.get(event.key())) is not None:
            self._preview_transform(event.modifiers() & ~modifier)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self._cancel_transform()
        super().focusOutEvent(event)

    def _scene_point(self, event):
        return self.viewportTransform().inverted()[0].map(event.position())

    def _cancel_stale_transform(self):
        if self._gesture is not None:
            item = self._gesture.item
            if (not isValid(item) or item.scene() is None or item is not self.selected_object()
                    or item.value != self._gesture.before):
                self._cancel_transform()

    def _preview_transform(self, modifiers, *, report_error=False):
        self._cancel_stale_transform()
        if self._gesture is None:
            return None
        try:
            candidate = self._gesture.candidate(self._cursor, modifiers)
        except ValueError as error:
            if report_error:
                self.transform_rejected.emit(str(error))
            return None
        self._gesture.item.set_transform_preview(candidate)
        self.object_preview_changed.emit()
        self.viewport().update()
        return candidate

    def _cancel_transform(self, *_):
        if self._gesture is not None:
            item = self._gesture.item
            self._gesture = None
            if isValid(item) and item.scene() is not None:
                item.set_transform_preview(None)
            self.object_preview_changed.emit()
            self.viewport().update()


class MapEditorWidget(QWidget):
    layer_action = Signal(str)
    layer_edit_requested = Signal(str, object)
    object_edit_requested = Signal(str, object)
    object_delete_requested = Signal(str)
    asset_import_requested = Signal()
    asset_place_requested = Signal(str, str, float, float)

    def __init__(self, undo_stack, queries, image_size, image_provider, image_path):
        super().__init__()
        self.setObjectName("mapEditorPage")
        self.project_root = None
        self.pending_camera = None
        self.view = MapEditorView()
        self.view.set_tool("select")
        self.view.scene().selectionChanged.connect(self._selection_changed)
        self.view.object_preview_changed.connect(self._selection_changed)
        self.view.world_clicked.connect(self._place)
        self.message = QLabel(
            "Выбор — выделить/перетащить · Пробел/панорама — перемещение · Escape — отмена жеста"
        )
        self.message.setWordWrap(True)
        self.message.setObjectName("mapStatus")
        bar = QToolBar(self)
        bar.setOrientation(Qt.Orientation.Vertical)
        self.tool_rail = bar
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        group = QButtonGroup(self)
        group.setExclusive(True)
        for title, name, ico in [
            ("Выделить / переместить", "select", "cursor"),
            ("Панорама", "pan", "hand"),
            ("Разместить ресурс", "place", "plus"),
        ]:
            button = QToolButton()
            button.setIcon(icon(ico))
            button.setToolTip(title)
            button.setAccessibleName(title)
            button.setCheckable(True)
            button.setChecked(name == "select")
            group.addButton(button)
            button.clicked.connect(lambda checked=False, n=name: self.view.set_tool(n))
            bar.addWidget(button)
            self.view.tool_changed.connect(lambda tool, b=button, n=name: b.setChecked(tool == n))
        bar.addSeparator()
        MapWidget.add_undo_actions(self, bar, undo_stack)
        fit = bar.addAction(icon("fit"), "Вся карта")
        fit.triggered.connect(
            lambda: self.view.fitInView(self.view.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        )
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(8, 8, 8, 8)
        left_layout.addWidget(QLabel("Слои"))
        self.layers = QListWidget()
        self.layers.setAccessibleName("Слои карты")
        self.layers.itemChanged.connect(self._layer_changed)
        self.layers.currentRowChanged.connect(self._layer_actions)
        left_layout.addWidget(self.layers, 2)
        layer_bar = QToolBar()
        layer_bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.layer_actions = {}
        for title, name, ico in [
            ("Новый слой", "add", "plus"),
            ("Выше", "up", "up"),
            ("Ниже", "down", "down"),
            ("Удалить слой", "delete", "delete"),
        ]:
            action = layer_bar.addAction(icon(ico), title)
            action.triggered.connect(lambda checked=False, n=name: self.layer_action.emit(n))
            self.layer_actions[name] = action
        left_layout.addWidget(layer_bar)
        left_layout.addWidget(QLabel("Библиотека объектов"))
        self.library_search = QLineEdit()
        self.library_search.setPlaceholderText("Найти объект…")
        self.library_search.setAccessibleName("Поиск объектов по названию или другому имени")
        left_layout.addWidget(self.library_search)
        self.assets = QListView()
        self.assets.setAccessibleName("Карточки объектов с изображениями")
        self.assets.setIconSize(QSize(48, 48))
        self.library_model = ObjectLibraryModel(
            queries, image_size, image_provider, image_path, self,
        )
        self.assets.setModel(self.library_model)
        self._library_selection = None
        self.library_model.modelAboutToBeReset.connect(self._remember_library_selection)
        self.library_model.modelReset.connect(
            lambda: self.select_library_card(self._library_selection)
        )
        self.library_search.textChanged.connect(self._search_library)
        left_layout.addWidget(self.assets, 3)
        import_button = QToolButton()
        import_button.setText("Импорт изображения…")
        import_button.setIcon(icon("plus"))
        import_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        import_button.clicked.connect(self.asset_import_requested)
        left_layout.addWidget(import_button)
        self.properties = QWidget()
        form = QFormLayout(self.properties)
        form.setContentsMargins(12, 12, 12, 12)
        self.selection_title = QLabel("Выберите объект на карте")
        form.addRow(self.selection_title)
        self.controls = {}
        self._displayed_values = {}
        for key, label, low, high in [
            ("x", "X", 0, 1e9),
            ("y", "Y", 0, 1e9),
            ("width", "Ширина", 0.01, 1e7),
            ("height", "Высота", 0.01, 1e7),
            ("rotation", "Поворот", -360, 360),
            ("z", "Порядок", 0, 9999),
        ]:
            box = QDoubleSpinBox()
            box.setRange(low, high)
            box.setDecimals(0 if key == "z" else 2)
            box.setAccessibleName(label)
            box.editingFinished.connect(self._apply_properties)
            form.addRow(label, box)
            self.controls[key] = box
        remove = QToolButton()
        remove.setIcon(icon("delete"))
        remove.setText("Удалить объект")
        remove.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        remove.clicked.connect(self._delete_selected)
        form.addRow(remove)
        self._selected = None
        left_layout.addWidget(self.properties)
        side_scroll = QScrollArea()
        side_scroll.setFrameShape(QFrame.Shape.NoFrame)
        side_scroll.setWidgetResizable(True)
        side_scroll.setWidget(left)
        side_scroll.setMinimumWidth(180)
        self.sidebar = side_scroll
        center = QWidget()
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(0)
        canvas = QHBoxLayout()
        canvas.setContentsMargins(0, 0, 0, 0)
        canvas.setSpacing(0)
        canvas.addWidget(bar)
        canvas.addWidget(self.view, 1)
        center_layout.addLayout(canvas, 1)
        center_layout.addWidget(self.message)
        self.splitter = QSplitter()
        self.splitter.addWidget(center)
        self.splitter.addWidget(side_scroll)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([800, 230])
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.splitter)
        self._selection_changed()

    def active_layer(self):
        item = self.layers.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def set_document(self, document):
        current = self.active_layer()
        old = [
            (
                self.layers.item(i).data(Qt.ItemDataRole.UserRole),
                self.layers.item(i).text(),
                self.layers.item(i).checkState(),
            )
            for i in range(self.layers.count())
        ]
        values = [
            (
                layer.id,
                layer.title,
                Qt.CheckState.Checked if layer.visible else Qt.CheckState.Unchecked,
            )
            for layer in reversed(document.layers)
        ]
        if old != values:
            blocker = QSignalBlocker(self.layers)
            self.layers.clear()
            for key, title, state in values:
                item = QListWidgetItem(title)
                item.setData(Qt.ItemDataRole.UserRole, key)
                item.setFlags(
                    item.flags() | Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsUserCheckable
                )
                item.setCheckState(state)
                self.layers.addItem(item)
                if key == current:
                    self.layers.setCurrentItem(item)
            if self.layers.currentRow() < 0 and self.layers.count():
                self.layers.setCurrentRow(0)
            del blocker
        self._layer_actions()
        self._selection_changed()

    def _layer_actions(self, *_):
        row, count = self.layers.currentRow(), self.layers.count()
        self.layer_actions["up"].setEnabled(row > 0)
        self.layer_actions["down"].setEnabled(0 <= row < count - 1)
        self.layer_actions["delete"].setEnabled(row >= 0)

    def _remember_library_selection(self):
        self._library_selection = self.assets.currentIndex().data(Qt.ItemDataRole.UserRole)

    def select_library_card(self, key):
        if key in self.library_model.ids:
            self.assets.setCurrentIndex(self.library_model.index(self.library_model.ids.index(key)))
        elif self.library_model.ids:
            self.assets.setCurrentIndex(self.library_model.index(0))

    def _search_library(self, text):
        self._remember_library_selection()
        self.library_model.filter(text)
        self.select_library_card(self._library_selection)

    def _layer_changed(self, item):
        self.layer_edit_requested.emit(
            item.data(Qt.ItemDataRole.UserRole),
            {"title": item.text(), "visible": item.checkState() == Qt.CheckState.Checked},
        )

    def _selection_changed(self):
        selected = self.view.selected_object()
        item = (selected.transform_preview or selected.value) if selected is not None else None
        self._selected = item.id if item else None
        self.properties.setVisible(item is not None)
        self.selection_title.setText("Изображение на карте" if item else "Выберите объект на карте")
        for key, box in self.controls.items():
            blocker = QSignalBlocker(box)
            box.setEnabled(item is not None)
            if item:
                box.setValue(getattr(item, key))
                self._displayed_values[key] = box.value()
            del blocker

    def _apply_properties(self):
        if self._selected:
            changes = {
                key: int(box.value()) if key == "z" else box.value()
                for key, box in self.controls.items()
                if self._displayed_values[key] != box.value()
            }
            if changes:
                self.object_edit_requested.emit(self._selected, changes)

    def _delete_selected(self):
        if self._selected:
            self.object_delete_requested.emit(self._selected)

    def select_object(self, key):
        self.view.select_object(key)

    def _place(self, x, y):
        card = self.assets.currentIndex().data(Qt.ItemDataRole.UserRole)
        layer = self.active_layer()
        if layer and card:
            self.asset_place_requested.emit(layer, card, x, y)
        else:
            self.message.setText("Выберите слой и карточку объекта в библиотеке")

    def image_ready(self, root, name):
        if root == self.project_root:
            self.library_model.image_ready(name)

    camera_state = MapWidget.camera_state
    restore_camera_state = MapWidget.restore_camera_state
