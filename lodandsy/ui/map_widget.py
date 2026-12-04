import math

from PySide6.QtCore import QEvent, QPointF, QRectF, QSettings, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QMenu,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from lodandsy.application.fog_geometry import state_path
from lodandsy.domain.map_document import resolve_token
from lodandsy.domain.map_fog import FogState
from lodandsy.ui.icons import icon
from lodandsy.ui.map_annotations import GridLayer, RasterObjectItem, TokenItem
from lodandsy.ui.project_tree_model import ENTITY_MIME_TYPE


class TileLayer(QGraphicsItem):
    def __init__(self, pyramid, tiles, view):
        super().__init__()
        self.pyramid, self.tiles = pyramid, tiles
        self.view = view
        self.last_tile_count = 0
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemUsesExtendedStyleOption)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.setZValue(-1000000)

    def boundingRect(self):
        return QRectF(0, 0, self.pyramid.width, self.pyramid.height)

    def paint(self, painter, option, widget=None):
        rect = option.exposedRect.intersected(self.boundingRect()).intersected(
            self.view.mapToScene(self.view.viewport().rect()).boundingRect()
        )
        self.last_tile_count = 0
        zoom = max(0.000001, abs(painter.deviceTransform().m11()))
        level = max(
            0, min(self.pyramid.max_level, self.pyramid.max_level + math.ceil(math.log2(zoom)))
        )
        factor = 2 ** (self.pyramid.max_level - level)
        span = 256 * factor
        while (
            level > 0
            and (math.ceil(rect.width() / span) + 1) * (math.ceil(rect.height() / span) + 1) > 128
        ):
            level -= 1
            factor *= 2
            span *= 2
        for y in range(
            max(0, int(rect.top() // span)),
            min(math.ceil(self.pyramid.height / span), math.ceil(rect.bottom() / span)),
        ):
            for x in range(
                max(0, int(rect.left() // span)),
                min(math.ceil(self.pyramid.width / span), math.ceil(rect.right() / span)),
            ):
                image = self.tiles.get(self.pyramid.tile_path(level, x, y))
                self.last_tile_count += 1
                target = QRectF(x * span, y * span, span, span)
                if image is None:
                    painter.fillRect(target, QColor("#202020"))
                else:
                    target.setWidth(min(image.width() * factor, self.pyramid.width - x * span))
                    target.setHeight(min(image.height() * factor, self.pyramid.height - y * span))
                    painter.drawImage(target, image)


class MapView(QGraphicsView):
    camera_changed = Signal(object)
    transient_changed = Signal(str, str, float, float)
    fullscreen_requested = Signal()
    exit_fullscreen_requested = Signal()
    world_clicked = Signal(float, float)
    card_dropped = Signal(str, float, float)
    token_moved = Signal(str, float, float)
    measurement_changed = Signal(object)
    token_action = Signal(str, str)
    token_selected = Signal(str)
    token_add_requested = Signal(float, float)
    note_add_requested = Signal(float, float)
    text_add_requested = Signal(float, float)
    tool_changed = Signal(str)
    model_changed = Signal()

    def __init__(self, role="viewer"):
        super().__init__()
        if role not in {"viewer", "editor", "player"}:
            raise ValueError("Unsupported map view role")
        self.role = role
        self.scene_images = None
        self._background = None
        self._display_ready = False
        self._model_ready = False
        self._source_rect = QRectF()
        self._fog_state = FogState()
        self._fog_path = QPainterPath()
        self._fog_preview = QPainterPath()
        self._fog_vertices = ()
        self._fog_snap = False
        self.vector_shapes = ()
        self.vector_portals = ()
        self.vector_notes = ()
        self.vector_texts = ()
        self.measurement = None
        self.measurement_mode = QSettings().value("maps/measurement", "grid")
        if self.measurement_mode not in {"grid", "geometry"}:
            self.measurement_mode = "grid"
        self._fog_selection = QPainterPath()
        self.fog_opacity = 0.5
        self.tool = "select"
        self._previous_tool = None
        self.setScene(QGraphicsScene(self))
        if role == "player":
            self.scene().setBackgroundBrush(Qt.GlobalColor.black)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.map_width, self.map_height = 1000, 700
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setAccessibleName("Карта: колесо — масштаб, перетаскивание — перемещение")
        self.setAcceptDrops(role != "player")
        self.card_exists = lambda key: False
        self._background = None
        self._tokens = []
        self._objects = {}
        self._grid = None
        self.scene().selectionChanged.connect(self._selection_changed)
        if role == "player":
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.setInteractive(False)
            self.setFrameShape(QGraphicsView.Shape.NoFrame)
        if role == "viewer":
            from lodandsy.ui.map_tools import MapToolState

            self.tool_state = MapToolState(self)
            self.tool_state.activate("select")

    @property
    def tool(self):
        return self.tool_state.active if hasattr(self, "tool_state") else self._editor_tool

    @tool.setter
    def tool(self, value):
        self._editor_tool = value

    @property
    def token_interaction_enabled(self):
        return self.role == "viewer" and self.tool_state.active == "select"

    def cancel_token_drag(self):
        self.measurement_changed.emit(None)
        for item in self._tokens:
            if getattr(item, "_dragging", False):
                item._cancelled = True
                item._dragging = False
                item.setPos(item._drag_origin)
                self.transient_changed.emit("token", item.token.id, item.x(), item.y())

    def paintEvent(self, event):
        if self.role == "player" and not self._display_ready:
            painter = QPainter(self.viewport())
            painter.fillRect(self.viewport().rect(), Qt.GlobalColor.black)
            painter.end()
            return
        super().paintEvent(event)

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        self._paint_measurement(painter)
        color = QColor("#000000")
        color.setAlphaF(1 if self.role == "player" else self.fog_opacity)
        painter.setBrush(color)
        pen = QPen(color, 2 if self.role == "player" else 0)
        pen.setCosmetic(True)
        painter.setPen(pen if self.role == "player" else Qt.PenStyle.NoPen)
        painter.drawPath(self._fog_path)
        if self.role != "player":
            painter.setPen(QPen(QColor("#dededb"), 0))
            painter.setBrush(QColor(180, 180, 180, 50))
            painter.drawPath(self._fog_preview)
            fog_tools = self.tool_state.fog if self.role == "viewer" else None
            if fog_tools is not None:
                painter.drawPath(fog_tools.brush_preview(rect))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(self._fog_selection)
            outline = fog_tools.brush_outline() if fog_tools is not None else None
            if outline is not None:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                for color, width in (("#191919", 3), ("#ffffff", 1)):
                    pen = QPen(QColor(color), width)
                    pen.setCosmetic(True)
                    painter.setPen(pen)
                    painter.drawPath(outline)
            # Overlay geometry is in logical viewport pixels, independent of map zoom/DPR.
            transform = painter.worldTransform()
            painter.resetTransform()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            for index, vertex in enumerate(self._fog_vertices):
                center = transform.map(QPointF(*vertex))
                snap = index == 0 and self._fog_snap
                painter.setPen(QPen(QColor("#ffffff"), 1.5))
                painter.setBrush(QColor("#73d6b2" if snap else "#303030"))
                radius = 7 if snap else 4
                painter.drawEllipse(center, radius, radius)
        painter.restore()
        from lodandsy.ui.map_vectors import paint_vectors

        paint_vectors(self, painter)
        if self.role == "player":
            outside = QPainterPath()
            outside.addRect(rect)
            visible = QPainterPath()
            visible.addRect(self._source_rect)
            painter.fillPath(outside.subtracted(visible), Qt.GlobalColor.black)

    def public_motion_visible(self, item, origin, target):
        from PySide6.QtGui import QPainterPathStroker

        if item.object_card:
            rect = item.boundingRect()
            corners = (rect.topLeft(), rect.topRight(), rect.bottomRight(), rect.bottomLeft())
            outline = [item.mapToScene(point) - item.scenePos() for point in corners]
            start = [point + QPointF(*origin) for point in outline]
            end = [point + QPointF(*target) for point in outline]
            corridor = QPainterPath()
            corridor.addPolygon(QPolygonF(start))
            sides = ([start[i - 1], start[i], end[i], end[i - 1]] for i in range(4))
            for polygon in (end, *sides):
                section = QPainterPath()
                section.addPolygon(QPolygonF(polygon))
                corridor = corridor.united(section)
            return not self._fog_path.intersects(corridor)

        segment = QPainterPath(QPointF(*origin))
        segment.lineTo(QPointF(*target))
        stroke = QPainterPathStroker()
        stroke.setWidth(max(item.boundingRect().width(), item.boundingRect().height()))
        corridor = stroke.createStroke(segment)
        for point in (origin, target):
            corridor.addRect(item.boundingRect().translated(QPointF(*point)))
        return not self._fog_path.intersects(corridor)

    def _paint_measurement(self, painter):
        if self.measurement is None:
            return
        from lodandsy.domain.map_measurements import distance

        key, origin, target = self.measurement
        item = next((i for i in self._tokens if i.token.id == key), None)
        if item is None or not item.isVisible():
            return
        segment = QPainterPath(QPointF(*origin))
        segment.lineTo(QPointF(*target))
        if self.role == "player" and not self.public_motion_visible(item, origin, target):
            return
        value = distance(self.grid, origin, target, self.measurement_mode)
        text = (
            "Масштаб не задан" if value is None else f"{value:.1f}".rstrip("0").rstrip(".") + " фт."
        )
        text += " · сетка" if self.measurement_mode == "grid" else " · геометрия"
        transform = painter.worldTransform()
        start, end = transform.map(QPointF(*origin)), transform.map(QPointF(*target))
        painter.save()
        painter.resetTransform()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#eeeeee"), 2))
        painter.drawLine(start, end)
        painter.drawEllipse(start, 4, 4)
        delta = end - start
        angle = math.atan2(delta.y(), delta.x())
        for offset in (-0.45, 0.45):
            painter.drawLine(
                end, end - QPointF(math.cos(angle + offset) * 10, math.sin(angle + offset) * 10)
            )
        label = painter.fontMetrics().boundingRect(text).adjusted(-6, -4, 6, 4)
        footprint = transform.mapRect(
            item.sceneBoundingRect() if item.object_card else item.boundingRect()
        )
        radius = max(footprint.width(), footprint.height()) / 2
        length = math.hypot(delta.x(), delta.y())
        normal = QPointF(delta.y() / length, -delta.x() / length) if length > 0 else QPointF(0, -1)
        if normal.y() > 0:
            normal = -normal
        spacing = (
            radius + abs(normal.x()) * label.width() / 2 + abs(normal.y()) * label.height() / 2 + 12
        )
        label.moveCenter(((start + end) / 2 + normal * spacing).toPoint())
        bounds = self.viewport().rect().adjusted(2, 2, -2, -2)
        if not bounds.contains(label):
            label.moveCenter(((start + end) / 2 - normal * spacing).toPoint())
        label.moveLeft(max(bounds.left(), min(label.left(), bounds.right() - label.width())))
        label.moveTop(max(bounds.top(), min(label.top(), bounds.bottom() - label.height())))
        painter.fillRect(label, QColor("#202020"))
        painter.drawText(label, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

    def viewportEvent(self, event):
        if self.role == "player" and event.type() == QEvent.Type.ToolTip:
            return True
        return super().viewportEvent(event)

    def bind_scene_images(self, pool):
        self.scene_images = pool
        self._image_owner = owner = object()
        self._image_items = {}
        self._image_timer = QTimer(self)
        self._image_timer.setSingleShot(True)
        self._image_timer.timeout.connect(self._collect_scene_images)
        self.scene().changed.connect(self._schedule_scene_images)
        pool.changed.connect(self._scene_image_changed)
        self.destroyed.connect(lambda: pool.demand(owner, {}))

    def _schedule_scene_images(self, *_):
        if getattr(self, "_image_owner", None) is not None and not self._image_timer.isActive():
            self._image_timer.start(0)

    def _collect_scene_images(self):
        requests, items = {}, {}
        if self.isVisible() and self._background is not None and (
            self.role != "player" or self._display_ready
        ):
            exposed = self.mapToScene(self.viewport().rect()).boundingRect()
            if self.role == "player":
                exposed = exposed.intersected(self._source_rect)
            zoom = abs(self.transform().m11()) * self.devicePixelRatioF()
            visible_items = self.scene().items(
                exposed, Qt.ItemSelectionMode.IntersectsItemBoundingRect,
            )
            for item in visible_items:
                if isinstance(item, (TokenItem, RasterObjectItem)) and (key := item.image_key):
                    rect = item.boundingRect()
                    crop = min(item.presentation.crop[2:]) if isinstance(item, TokenItem) else 1
                    pixels = max(rect.width(), rect.height()) * zoom / crop
                    requests[key] = max(pixels, requests.get(key, 0))
                    items.setdefault(key, []).append(item)
        self._image_items = items
        self.scene_images.demand(self._image_owner, requests)

    def _scene_image_changed(self, key):
        for item in self._image_items.get(key, ()):
            if item.scene() is self.scene() and item.image_key == key:
                item.update()

    def showEvent(self, event):
        super().showEvent(event)
        self._schedule_scene_images()

    def _release_scene_images(self):
        if getattr(self, "_image_owner", None) is not None:
            self._image_timer.stop()
            self._image_items.clear()
            self.scene_images.demand(self._image_owner, {})

    def close_scene_images(self):
        self._release_scene_images()
        self._image_owner = None

    def hideEvent(self, event):
        self._release_scene_images()
        super().hideEvent(event)

    def _publish_camera(self):
        self._schedule_scene_images()
        if getattr(self, "role", None) == "viewer" and self._background is not None:
            self.camera_changed.emit(self.mapToScene(self.viewport().rect()).boundingRect())

    def follow_camera(self, rect):
        if self.role != "player" or rect.isEmpty():
            return
        self._source_rect = QRectF(rect)
        self.setSceneRect(rect)
        self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)
        self._display_ready = self._background is not None and self._model_ready
        self._schedule_scene_images()
        self.viewport().update()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self._publish_camera()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, "role", None) == "player" and not self._source_rect.isEmpty():
            self.follow_camera(self._source_rect)
        else:
            self._publish_camera()

    def fitInView(self, *args):
        super().fitInView(*args)
        self._publish_camera()

    def mouseDoubleClickEvent(self, event):
        if self.role == "player":
            self.fullscreen_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def set_pyramid(self, pyramid, tiles):
        if self._background is not None:
            self.scene().removeItem(self._background)
        self._background = TileLayer(pyramid, tiles, self)
        self.scene().addItem(self._background)
        self.map_width, self.map_height = pyramid.width, pyramid.height
        tiles.ready.connect(self.viewport().update)
        self.scene().setSceneRect(QRectF(0, 0, self.map_width, self.map_height))
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        if self.role == "player":
            self.follow_camera(self._source_rect)

    def set_annotations(
        self,
        document,
        card_resolver,
        root,
        assets,
        provider,
        *,
        fog_path=None,
        participant_resolver=None,
    ):
        if self.role == "player":
            self._display_ready = False
        if self._fog_state != document.fog or fog_path is not None:
            self._fog_path = fog_path if fog_path is not None else state_path(document.fog)
            self._fog_state = document.fog
        self.vector_shapes = document.shapes
        self.vector_portals = document.portals if self.role != "player" else ()
        self.vector_notes = document.notes if self.role == "viewer" else ()
        self.vector_texts = document.texts if self.role == "viewer" else ()
        self.grid = document.grid
        previous = {item.token.id: item for item in self._tokens}
        tokens = (tuple(token for token in document.tokens if not token.hidden)
                  if self.role == "player" else document.tokens)
        current_ids = {token.id for token in tokens}
        for key in previous.keys() - current_ids:
            self.scene().removeItem(previous[key])
        rect = QRectF(0, 0, self.map_width, self.map_height)
        if self._grid is None or self._grid.grid != document.grid or self._grid.rect != rect:
            if self._grid is not None:
                self.scene().removeItem(self._grid)
            self._grid = GridLayer(document.grid, self)
            self.scene().addItem(self._grid)
        items = []
        for token in tokens:
            try:
                card = card_resolver(token.card_id)
            except ValueError:
                card = None
            presentation = resolve_token(token, card, feet_per_cell=document.grid.feet_per_cell)
            inventory = None
            if self.role != "player" and token.actor_id and participant_resolver:
                from dataclasses import replace

                name, summary, inventory = participant_resolver(token.card_id, token.actor_id)
                presentation = replace(
                    presentation, label=token.label_override or name, summary=summary
                )
            asset = assets.get(presentation.asset_id)
            path = asset.path if asset else None

            item = previous.get(token.id)
            if item is None:
                item = TokenItem(token, presentation, self, root, path, provider)
                self.scene().addItem(item)
            elif (
                item.token != token
                or item.root != root
                or item.asset_path != path
                or item.presentation != presentation
                or item.cell_size != document.grid.cell_size
                or bool(item.flags() & QGraphicsItem.GraphicsItemFlag.ItemIsMovable)
                != (self._background is not None and self.token_interaction_enabled)
            ):
                item.set_value(token, presentation, root, path, provider)
            item.object_card = card is not None and card.card_type == "object"
            item.has_inventory = inventory is not None
            items.append(item)
        self._tokens = items

        layers = {layer.id: layer for layer in document.layers}
        for item in items:
            item.setVisible(item.token.layer_id is None or layers[item.token.layer_id].visible)
            item.setAcceptedMouseButtons(
                Qt.MouseButton.NoButton
                if not self.token_interaction_enabled
                else Qt.MouseButton.LeftButton | Qt.MouseButton.RightButton
            )
        ids = {o.id for o in document.objects}
        for key in self._objects.keys() - ids:
            self.scene().removeItem(self._objects.pop(key))
        for value in document.objects:
            layer = layers[value.layer_id]
            asset = assets.get(value.asset_id)
            path = asset.path if asset else None
            if value.id in self._objects:
                self._objects[value.id].set_value(value, layer, path, root, provider)
            else:
                item = RasterObjectItem(value, layer, self, path, root, provider)
                self.scene().addItem(item)
                self._objects[value.id] = item

        self._model_ready = True
        self.model_changed.emit()
        self._schedule_scene_images()
        if self.role == "player":
            self.follow_camera(self._source_rect)
        if self.role != "player":
            bounds = QRectF(0, 0, self.map_width, self.map_height)
            for item in (*self._tokens, *self._objects.values()):
                if item.isVisible():
                    bounds = bounds.united(item.sceneBoundingRect())
            self.scene().setSceneRect(bounds)
        self.viewport().update()

    def _selection_changed(self):
        if self.role == "player":
            return
        for item in self.scene().selectedItems():
            if isinstance(item, TokenItem):
                self.token_selected.emit(item.token.id)
                break

    def select_token(self, token_id, *, center=True):
        for item in self._tokens:
            item.setSelected(item.token.id == token_id)
            if center and item.token.id == token_id:
                self.centerOn(item)

    def selected_token_id(self):
        return next(
            (item.token.id for item in self.scene().selectedItems() if isinstance(item, TokenItem)),
            None,
        )

    def refresh_participant(self, card_id, actor_id, resolver):
        if self.role == "player":
            return
        from dataclasses import replace

        name, summary, inventory = resolver(card_id, actor_id)
        for item in self._tokens:
            if item.token.card_id == card_id and item.token.actor_id == actor_id:
                presentation = replace(
                    item.presentation, label=item.token.label_override or name, summary=summary
                )
                item.set_value(item.token, presentation, item.root, item.asset_path, item.provider)
                item.has_inventory = inventory is not None

    def _drag_card(self, event):
        if (
            self.role != "viewer"
            or self._background is None
            or not event.mimeData().hasFormat(ENTITY_MIME_TYPE)
        ):
            return None
        try:
            key = bytes(event.mimeData().data(ENTITY_MIME_TYPE)).decode("utf-8")
        except UnicodeDecodeError:
            return None
        return key if self.card_exists(key) else None

    def dragEnterEvent(self, event):
        if self._drag_card(event):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        key = self._drag_card(event)
        point = self.mapToScene(event.position().toPoint())
        if key and 0 <= point.x() <= self.map_width and 0 <= point.y() <= self.map_height:
            self.card_dropped.emit(key, point.x(), point.y())
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def set_tool(self, name):
        if self.role == "viewer":
            self.tool_state.activate(name)
            return
        if self.role != "editor" or name not in {"select", "pan", "place"}:
            return
        self.tool = name
        self.setDragMode(
            QGraphicsView.DragMode.ScrollHandDrag
            if name == "pan"
            else QGraphicsView.DragMode.RubberBandDrag
        )
        self.viewport().setCursor(
            Qt.CursorShape.OpenHandCursor
            if name == "pan"
            else Qt.CursorShape.CrossCursor
            if name == "place"
            else Qt.CursorShape.ArrowCursor
        )
        self.tool_changed.emit(name)

    def mousePressEvent(self, event):
        if self.role == "player":
            self.setFocus()
            event.accept()
            return
        if (
            self.role == "editor"
            and self.tool == "place"
            and event.button() == Qt.MouseButton.LeftButton
        ):
            point = self.mapToScene(event.position().toPoint())
            if (
                self._background is not None
                and 0 <= point.x() <= self.map_width
                and 0 <= point.y() <= self.map_height
            ):
                self.world_clicked.emit(point.x(), point.y())
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if self.role == "player":
            if event.key() == Qt.Key.Key_F11:
                self.fullscreen_requested.emit()
            elif event.key() == Qt.Key.Key_Escape:
                self.exit_fullscreen_requested.emit()
            event.accept()
            return
        if self.role == "editor" and event.key() == Qt.Key.Key_Space:
            if not event.isAutoRepeat() and self._previous_tool is None:
                self._previous_tool = self.tool
                self.set_tool("pan")
            event.accept()
            return
        if self.role == "editor" and event.key() == Qt.Key.Key_Escape:
            self.scene().clearSelection()
            self.set_tool("select")
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key.Key_Space and self._previous_tool is not None:
            if not event.isAutoRepeat():
                tool, self._previous_tool = self._previous_tool, None
                self.set_tool(tool)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self.measurement_changed.emit(None)
        if self._previous_tool is not None:
            tool, self._previous_tool = self._previous_tool, None
            self.set_tool(tool)
        super().focusOutEvent(event)

    def wheelEvent(self, event):
        event.accept()
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if self.role == "player" or not delta:
            return
        scale = self.transform().m11()
        target = max(
            self.minimum_zoom(), min(16, scale * (1.2 if delta > 0 else 1 / 1.2))
        )
        if target == scale:
            return
        cursor = event.position()
        world = self.viewportTransform().inverted()[0].map(cursor)
        with QSignalBlocker(self):
            self.scale(target / scale, target / scale)
            error = self.viewportTransform().map(world) - cursor
            horizontal, vertical = self.horizontalScrollBar(), self.verticalScrollBar()
            horizontal.setValue(horizontal.value() + round(error.x()))
            vertical.setValue(vertical.value() + round(error.y()))
        self._publish_camera()

    def contextMenuEvent(self, event):
        if self.role == "player":
            event.accept()
            return
        item = self.itemAt(event.pos())
        while item is not None and not isinstance(item, (TokenItem, RasterObjectItem)):
            item = item.parentItem()
        if item is not None and (isinstance(item, TokenItem) or self.role == "editor"):
            super().contextMenuEvent(event)
            return
        if self.role == "editor":
            return
        point = self.mapToScene(event.pos())
        if 0 <= point.x() <= self.map_width and 0 <= point.y() <= self.map_height:
            menu = QMenu(self)
            token = menu.addAction("Добавить токен…")
            token.setEnabled(self._background is not None)
            selected = menu.exec(event.globalPos())
            if selected == token:
                self.token_add_requested.emit(point.x(), point.y())

    def camera(self):
        center = self.mapToScene(self.viewport().rect().center())
        return {
            "x": center.x() / self.map_width,
            "y": center.y() / self.map_height,
            "zoom": self.transform().m11(),
        }

    def minimum_zoom(self):
        bounds = self.sceneRect().united(QRectF(0, 0, self.map_width, self.map_height))
        fit = min(
            max(1, self.viewport().width()) / max(1, bounds.width()),
            max(1, self.viewport().height()) / max(1, bounds.height()),
        )
        return max(1e-8, min(0.01, fit / 16))

    def restore_camera(self, state):
        values = [state.get(key) for key in ["x", "y", "zoom"]]
        if not all(type(value) in (int, float) and math.isfinite(value) for value in values):
            return
        x, y, zoom = values
        self.resetTransform()
        self.scale(max(self.minimum_zoom(), min(16, zoom)), max(self.minimum_zoom(), min(16, zoom)))
        bounds = self.sceneRect().united(QRectF(0, 0, self.map_width, self.map_height))
        self.centerOn(
            QPointF(
                max(bounds.left(), min(bounds.right(), x * self.map_width)),
                max(bounds.top(), min(bounds.bottom(), y * self.map_height)),
            )
        )
        self._publish_camera()


class MapWidget(QWidget):
    grid_requested = Signal()
    grid_visibility_requested = Signal(bool)
    editor_requested = Signal()
    presentation_requested = Signal()

    def __init__(self, undo_stack):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        self.message = QLabel("Загрузка изображения…")
        self.message.setWordWrap(True)
        self.message.setObjectName("mapStatus")
        self.view = MapView()
        from lodandsy.ui.fog_tools import FogTools
        from lodandsy.ui.map_tools import MapToolbars
        from lodandsy.ui.map_vectors import VectorTools

        self.fog_tools = FogTools(self.view, self)
        self.vector_tools = VectorTools(self.view, self)
        self.tools = MapToolbars(self.view, self.fog_tools, self.vector_tools, self)
        self.tool_state = self.view.tool_state
        self.token_add = self.tools.actions["token"]
        self.add_undo_actions(self.tools.general, undo_stack, native=True)
        self.tools.populate_general()
        self.tools.grid_settings_requested.connect(self.grid_requested)
        self.tools.grid_toggled.connect(self.grid_visibility_requested)
        self.tools.editor_requested.connect(self.editor_requested)
        self.tools.presentation_requested.connect(self.presentation_requested)
        layout.addWidget(self.tools.general)
        layout.addWidget(self.message)
        body = QHBoxLayout()
        body.setSpacing(6)
        body.addWidget(self.tools.sidebar)
        body.addWidget(self.view, 1)
        layout.addLayout(body, 1)
        self.tool_state.activate("select")
        self.pending_camera = None
        self.project_root = None

    def heightForWidth(self, width):
        # ADS wraps documents in QScrollArea. A wrapped hint must not turn the
        # map viewport's preferred height into a minimum and hide the toolbar.
        return self.minimumSizeHint().height()

    def hideEvent(self, event):
        self.tool_state.cancel()
        self.tool_state.restore_space()
        super().hideEvent(event)

    def add_undo_actions(self, bar, stack, *, native=False):
        for name, shortcut, action in [
            ("undo", "Ctrl+Z", stack.createUndoAction(self, "Отменить")),
            ("redo", "Ctrl+Y", stack.createRedoAction(self, "Повторить")),
        ]:
            action.setIcon(icon(name, 18, stroke_width=1.15) if native else icon(name))
            action.setShortcut(shortcut)

            def update_tip(a=action, key=shortcut):
                text = a.text() + " · " + key
                if a.toolTip() != text:
                    a.setToolTip(text)

            action.changed.connect(update_tip)
            update_tip()
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            self.addAction(action)
            if native:
                bar.addAction(action)
            else:
                button = QToolButton(bar)
                button.setDefaultAction(action)
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
                button.setAccessibleName("Отменить" if name == "undo" else "Повторить")
                bar.addWidget(button)

    def camera_state(self):
        if self.pending_camera is not None:
            return self.pending_camera
        return self.view.camera() if self.view._background is not None else None

    def restore_camera_state(self, state):
        if self.view._background is None:
            self.pending_camera = state
        else:
            self.view.restore_camera(state)
            self.pending_camera = None
