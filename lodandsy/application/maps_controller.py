"""Map viewer/editor lifecycle and native resources; dependencies are explicit public contracts."""

import json
from dataclasses import asdict, replace
from functools import cache
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from PySide6.QtCore import QEventLoop, QObject, QRectF, QSettings, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox, QProgressDialog

from lodandsy.application.background_tasks import BackgroundTasks
from lodandsy.application.clipboard import clipboard_writer
from lodandsy.application.fog_geometry import state_path
from lodandsy.application.map_pyramid import MAX_SOURCE_BYTES, ensure_pyramid
from lodandsy.application.map_tiles import MapTiles
from lodandsy.domain.map_document import MapPortal, MapText, PlacedAssetObject, resolve_token
from lodandsy.domain.module_values import validate_id
from lodandsy.ui.entity_picker import EntityPicker
from lodandsy.ui.map_editor import MapEditorWidget
from lodandsy.ui.map_portrait import MapPortrait
from lodandsy.ui.map_presentation import MapPresentation
from lodandsy.ui.map_settings_dialogs import MapGridDialog, MapPortalDialog
from lodandsy.ui.map_widget import MapWidget

MAP_OBJECT_MIME = "application/x-lodandsy-map-object+json"


class MapsController(QObject):
    import_finished = Signal()
    busy_changed = Signal()
    import_progress = Signal(int)
    inspector_context_changed = Signal(str)

    def __init__(
        self,
        window,
        windows,
        service,
        cards,
        resources,
        media,
        actions,
        open_card,
        ensure_project,
        request_card_creation,
        show_created_card,
        queries,
    ):
        super().__init__(window)
        self.window, self.windows, self.service, self.cards = window, windows, service, cards
        self.resources, self.media, self.actions = resources, media, actions
        self.open_card, self.ensure_project = open_card, ensure_project
        self.open_participant = None
        self.open_participant_inventory = lambda card_id, actor_id: None
        self.tasks = BackgroundTasks(self, workers=2, name="map-images")
        self.request_card_creation = request_card_creation
        self.show_created_card = show_created_card
        self.queries = queries
        self.request_note_document = lambda: None
        self.choose_note_target = lambda previous: None
        self.open_note_target = lambda kind, key: None
        self.note_target_info = lambda kind, key: None
        self.token_card_types = ()
        self.choose_token_actor = lambda card: (None, True)
        self.tiles = MapTiles(self)
        self._cancel = Event()
        self._decode_cancels = set()
        self.presentations = {}
        self._portrait = None
        self._portrait_views = []
        self._compiled_fog = {}
        self._map_ui = {}
        self._map_editor_ui = {}
        self._card_maps = {}
        self._actor_maps = {}
        self.show_inspector_page = lambda widget: None
        self.show_inspector_control = lambda widget: None
        self.show_actor = lambda card_id, actor_id, scale=None: None
        self.update_actor_scale = lambda card_id, actor_id, scale: None
        self.progress = None
        self.importing = False
        service.map_changed.connect(self._refresh_map)
        service.map_destination_changed.connect(self._portal_dependents)
        service.map_deleted.connect(self._portal_dependents)
        service.history_blocked.connect(window.show_notice)
        service.map_deleted.connect(self.close_presentation)
        service.map_deleted.connect(lambda key: self.windows.close_window(f"map:{key}"))
        service.map_deleted.connect(lambda key: self.windows.close_window(f"map-editor:{key}"))
        service.core.replaced.connect(self.reset)
        queries.changed.connect(self._note_references_changed)
        cards.card_created.connect(self.card_changed)
        cards.card_changed.connect(self.card_changed)
        cards.actor_changed.connect(self._actor_changed)

    def reset(self):
        self._close_portrait()
        for key in tuple(self.presentations):
            self.close_presentation(key)
        self._cancel.set()
        for cancel in self._decode_cancels:
            cancel.set()
        self._decode_cancels.clear()
        self.tasks.invalidate()
        self.tiles.reset()
        self._map_ui.clear()
        self._map_editor_ui.clear()
        self._card_maps.clear()
        self._actor_maps.clear()
        self._compiled_fog.clear()
        if self.importing:
            if self.progress:
                self.progress.close()
                self.progress.deleteLater()
                self.progress = None
            self.importing = False
            self.busy_changed.emit()
            self.import_finished.emit()

    def shutdown(self):
        self._close_portrait()
        for key in tuple(self.presentations):
            self.close_presentation(key)
        self.wait_import()
        for cancel in self._decode_cancels:
            cancel.set()
        self.tasks.shutdown()
        self.tiles.shutdown()

    def capture_ui(self):
        def capture(prefix, saved):
            result = dict(saved)
            for key in self.windows.window_keys():
                if key.startswith(prefix):
                    camera = self.windows.find_window(key).widget().camera_state()
                    if camera is not None:
                        result[key[len(prefix) :]] = camera
            return result

        return {
            "maps": capture("map:", self._map_ui),
            "map_editors": capture("map-editor:", self._map_editor_ui),
        }

    def restore_ui(self, values):
        for name, prefix, saved in [
            ("maps", "map:", self._map_ui),
            ("map_editors", "map-editor:", self._map_editor_ui),
        ]:
            for key, camera in values.get(name, {}).items():
                if key in self.service.maps and isinstance(camera, dict):
                    saved[key] = camera
                    window = self.windows.find_window(prefix + key)
                    if window:
                        window.widget().restore_camera_state(camera)

    def wait_import(self):
        if self.importing:
            loop = QEventLoop()
            self.import_finished.connect(loop.quit)
            try:
                if self.importing:
                    loop.exec()
            finally:
                self.import_finished.disconnect(loop.quit)

    def request_map(self, parent_id=None):
        project = self.resources
        if project.store is None and not self.ensure_project():
            return
        filename, _ = QFileDialog.getOpenFileName(
            self.window,
            "Изображение карты",
            "",
            "Изображения (*.png *.jpg *.jpeg *.bmp *.gif *.webp)",
        )
        if not filename:
            return
        title, accepted = QInputDialog.getText(self.window, "Новая карта", "Название:")
        if accepted and title.strip():
            self.import_map(Path(filename), title, parent_id)

    def import_map(self, path, title, parent_id=None):
        from lodandsy.domain.module_values import validate_title

        title = validate_title(title)
        if parent_id is not None:
            self.service.core.entities.get(parent_id)
        project = self.resources
        if self.importing or project.store is None:
            raise ValueError("Дождитесь импорта или выберите проект")
        store = project.store
        known_assets = tuple(project.assets.values())
        self.importing = True
        self._cancel = cancel = Event()
        self.progress = QProgressDialog(
            "Импорт и построение пирамиды…", "Отмена", 0, 100, self.window
        )
        self.progress.setAutoClose(False)
        self.progress.setMinimumDuration(0)
        self.progress.canceled.connect(self._cancel.set)
        self.import_progress.connect(self.progress.setValue)
        self.busy_changed.emit()
        self.window.statusBar().showMessage("Импорт изображения…")

        def operation():
            # Decode before copying; no DB reference is published until bytes are ready.
            asset = store.import_asset(
                path,
                known_assets=known_assets,
                max_bytes=MAX_SOURCE_BYTES,
                cancelled=cancel.is_set,
            )
            pyramid = ensure_pyramid(store.root, asset, cancel, self.import_progress.emit)
            return asset, pyramid

        def complete(value, error):
            try:
                if error:
                    if not self._cancel.is_set():
                        self._error(error)
                else:
                    asset, image = value
                    if parent_id is not None:
                        self.service.core.entities.get(parent_id)
                    project.assets[asset.id] = asset
                    document = self.service.create_map(title, asset.id, parent_id)
                    self.open_map(document.id)
            except (OSError, ValueError) as failure:
                self._error(failure)
            finally:
                self.importing = False
                self.progress.close()
                self.progress.deleteLater()
                self.progress = None
                self.window.statusBar().clearMessage()
                self.busy_changed.emit()
                self.import_finished.emit()

        self.tasks.run(operation, complete)

    def _error(self, error):
        QMessageBox.warning(self.window, "Карты и инструменты", str(error))

    def open_map(self, map_id):
        if self._portrait and self._portrait[0] != map_id:
            self._close_portrait()
        return self._open_map_view(map_id, False)

    def open_map_editor(self, map_id):
        self.service.initialize_layers(map_id)
        return self._open_map_view(map_id, True)

    def _open_map_view(self, map_id, editor):
        document = self.service.get_map(map_id)
        key = ("map-editor:" if editor else "map:") + map_id
        title = ("Редактор карты · " if editor else "") + document.title
        existing = self.windows.find_window(key)
        if existing:
            return self.windows.focus_window(key)

        generation = self.service.core.generation

        def factory():
            widget = (
                MapEditorWidget(
                    self.service.undo_stack(map_id),
                    self.queries,
                    self.asset_size,
                    self.asset_preview,
                    self.asset_path,
                )
                if editor
                else MapWidget(self.service.undo_stack(map_id))
            )
            widget.view.transient_changed.connect(
                lambda kind, key, x, y: self._transient(map_id, kind, key, x, y, widget.view)
            )
            widget.project_root = self.resources.root
            widget.view.bind_scene_images(self.media.scene_images)
            if editor:
                self.media.ready.connect(widget.image_ready)
                widget.layer_action.connect(
                    lambda action: self._editor_layer_action(map_id, action)
                )
                widget.layer_edit_requested.connect(
                    lambda key, changes: self._edit_layer(map_id, key, changes)
                )
                widget.object_edit_requested.connect(
                    lambda key, changes: self.service.edit_object(map_id, key, **changes)
                )
                widget.object_delete_requested.connect(
                    lambda key: self.service.delete_object(map_id, key)
                )
                widget.asset_import_requested.connect(lambda: self._editor_import_asset(map_id))
                widget.asset_place_requested.connect(
                    lambda layer, asset, x, y: self._editor_place(map_id, layer, asset, x, y)
                )
                widget.view.object_transformed.connect(
                    lambda before, after: self._editor_transform(map_id, before, after)
                )
                widget.view.transform_rejected.connect(self.window.show_notice)
                widget.view.object_action.connect(
                    lambda key, action: self._editor_object_action(map_id, key, action, widget)
                )
            else:

                def place_portal(x, y):
                    if self._portal_choose(map_id, x, y):
                        widget.tool_state.activate("select")

                widget.vector_tools.portal_requested.connect(place_portal)
                widget.vector_tools.portal_opened.connect(
                    lambda key: self._portal_open(map_id, key)
                )
                widget.vector_tools.portal_edited.connect(
                    lambda key: self._portal_edit(map_id, key)
                )

                def put_vector(value):
                    document = self.service.get_map(map_id)
                    vectors = (
                        *document.shapes, *document.portals, *document.notes, *document.texts,
                    )
                    created = all(v.id != value.id for v in vectors)
                    if self._put_vector(map_id, value) and created:
                        widget.tool_state.activate("select")

                widget.vector_tools.committed.connect(put_vector)
                widget.vector_tools.note_action.connect(
                    lambda key, action: self._note_action(map_id, key, action)
                )
                widget.view.note_add_requested.connect(
                    lambda x, y: self._place_note(map_id, x, y, widget)
                )
                widget.view.text_add_requested.connect(
                    lambda x, y: self._place_text(map_id, x, y, widget)
                )
                widget.tools.show_token_requested.connect(
                    lambda: self._token_action(map_id, widget.view.selected_token_id(), "show")
                )
                widget.vector_tools.token_transformed.connect(
                    lambda before, after: self._transform_token(map_id, before, after)
                )
                widget.vector_tools.removed.connect(
                    lambda key: self.service.delete_vector(map_id, key)
                )
                widget.vector_tools.inspector_requested.connect(
                    lambda _panel: self.inspector_context_changed.emit(map_id)
                )
                widget.tool_state.changed.connect(
                    lambda _tool: self.inspector_context_changed.emit(map_id)
                )
                widget.fog_tools.edited.connect(
                    lambda path, erase: self._fog_edit(map_id, path, erase, widget)
                )
                widget.fog_tools.deleted.connect(
                    lambda key: self.service.delete_fog_region(map_id, key)
                )
                widget.presentation_requested.connect(lambda: self.open_presentation(map_id))
                widget.view.camera_changed.connect(lambda rect: self._camera_changed(map_id, rect))
                widget.editor_requested.connect(lambda: self.open_map_editor(map_id))
                widget.grid_requested.connect(lambda: self._grid_settings(map_id))
                widget.grid_visibility_requested.connect(
                    lambda enabled: self.service.edit_map(
                        map_id,
                        grid=replace(self.service.get_map(map_id).grid, enabled=enabled),
                        command="Показать / скрыть сетку",
                    )
                )
                widget.view.token_moved.connect(
                    lambda token, x, y: self._move_token(map_id, token, x, y, widget.view)
                )
                widget.view.measurement_changed.connect(
                    lambda value: self._measurement(map_id, value, widget.view.measurement_mode)
                )
                widget.tools.measurement_mode.activated.connect(
                    lambda index: self._set_measurement_mode(
                        map_id, widget.tools.measurement_mode.itemData(index)
                    )
                )
                widget.view.token_action.connect(
                    lambda token, action: self._token_action(map_id, token, action)
                    if generation == self.service.core.generation else None
                )
                widget.view.scene().selectionChanged.connect(
                    lambda: self.inspector_context_changed.emit(map_id)
                )
                widget.view.token_add_requested.connect(lambda x, y: self._add_token(map_id, x, y))
                widget.view.card_exists = self._is_card
                widget.view.card_dropped.connect(
                    lambda card, x, y: self._drop_card(map_id, card, x, y)
                )

            return widget

        window = self.windows.open_window(key, title, factory)
        if not editor:
            window.closed.connect(lambda closed: self.close_presentation(map_id))
            window.closed.connect(lambda closed: self._release_inspector_pages(closed.widget()))
        window.closed.connect(
            lambda closed: self._remember_map_camera(map_id, closed.widget(), editor)
        )
        window.closed.connect(lambda closed: closed.widget().view.close_scene_images())
        widget = window.widget()
        cancel = Event()
        self._decode_cancels.add(cancel)
        window.closed.connect(lambda closed: cancel.set())

        self.tiles.failed.connect(widget.message.setText)
        self.tiles.failed.connect(widget.message.show)

        def loaded(pyramid, error):
            self._decode_cancels.discard(cancel)
            if self.windows.find_window(key) is not window:
                return
            if error:
                widget.message.setText("Изображение недоступно: " + error)
                widget.message.show()
            else:
                widget.view.set_pyramid(pyramid, self.tiles)
                presentation = self.presentations.get(map_id)
                if presentation:
                    presentation.view.set_pyramid(pyramid, self.tiles)
                if not editor:
                    widget.token_add.setEnabled(True)
                widget.message.setText(
                    "Выбор / панорама / размещение · Escape — отмена жеста" if editor else ""
                )
            widget.message.setVisible(bool(widget.message.text()))
            self._refresh_map(map_id)
            cameras = self._map_editor_ui if editor else self._map_ui
            camera = widget.pending_camera or cameras.get(map_id)
            if camera:
                widget.view.restore_camera(camera)
            widget.pending_camera = None
            if not editor:
                widget.view._publish_camera()

        other = self.windows.find_window(("map:" if editor else "map-editor:") + map_id)
        if other and other.widget().view._background is not None:
            loaded(other.widget().view._background.pyramid, None)
        else:
            project = self.resources
            asset = project.assets.get(document.asset_id)
            if asset and self.resources.root:
                root = self.resources.root
                self.tasks.run(lambda: ensure_pyramid(root, asset, cancel), loaded)
            else:
                loaded(None, "ресурс отсутствует")
        self._refresh_map(map_id)
        return window

    def _fog_edit(self, map_id, path, erase, widget):
        try:
            self.service.edit_fog(map_id, path, erase=erase)
        except ValueError as error:
            widget.fog_tools.notice.setText(str(error))

    def open_presentation(self, map_id):
        existing = self.presentations.get(map_id)
        if existing:
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return existing
        if self.presentations:
            self.open_map(map_id)
            self._retarget_presentation(map_id)
            return self.presentations[map_id]
        viewer = self.windows.find_window("map:" + map_id)
        if viewer is None:
            viewer = self.open_map(map_id)
        document = self.service.get_map(map_id)
        presentation = MapPresentation(document.title)
        presentation.view.bind_scene_images(self.media.scene_images)
        self.presentations[map_id] = presentation
        presentation.map_id = map_id
        presentation.closed.connect(self._close_portrait)
        presentation.closed.connect(lambda: self.presentations.pop(presentation.map_id, None))
        self._refresh_map(map_id)
        background = viewer.widget().view._background
        if background is not None:
            presentation.view.set_pyramid(background.pyramid, self.tiles)
            self._refresh_map(map_id)
            viewer.widget().view._publish_camera()
        presentation.show()
        return presentation

    def close_presentation(self, map_id):
        if self._portrait and self._portrait[0] == map_id:
            self._close_portrait()
        presentation = self.presentations.get(map_id)
        if presentation:
            presentation.close()

    def _camera_changed(self, map_id, rect):
        presentation = self.presentations.get(map_id)
        if presentation:
            presentation.follow_camera(rect)

    def _close_portrait(self):
        self._portrait = None
        views, self._portrait_views = self._portrait_views, []
        for overlay in views:
            overlay.close()

    def _show_portrait(self, map_id, token):
        if token.hidden:
            self.window.show_notice("Сначала покажите токен игрокам")
            return
        window = self.windows.find_window("map:" + map_id)
        if not window:
            return
        resolved = resolve_token(token, self.cards.get_card(token.card_id))
        asset = self.resources.assets.get(resolved.asset_id)
        if not asset:
            self._error("Исходное изображение токена отсутствует")
            return
        view = window.widget().view
        item = next((i for i in view._tokens if i.token.id == token.id), None)
        hidden = (
            item is None
            or not item.isVisible()
            or view._fog_path.intersects(
                item.mapToScene(item.shape()) if item.object_card else item.sceneBoundingRect()
            )
        )
        generation = self.service.core.generation
        if (
            hidden
            and QMessageBox.question(
                self.window,
                "Показ скрытого изображения",
                "Показать игрокам только изображение скрытого токена?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        if generation != self.service.core.generation:
            return
        current = next((v for v in self.service.get_map(map_id).tokens if v.id == token.id), None)
        if (
            current != token
            or resolve_token(current, self.cards.get_card(token.card_id)).asset_id
            != resolved.asset_id
            or resolved.asset_id not in self.resources.assets
        ):
            self._error("Источник изображения изменён. Повторите показ.")
            return
        self._close_portrait()
        self._portrait = (map_id, token.id, resolved.asset_id)
        targets = [view]
        if map_id in self.presentations:
            targets.append(self.presentations[map_id].view)
        for target in targets:
            overlay = MapPortrait(
                target, self.resources.root, asset.path, self.media.scene_images
            )
            overlay.dismissed.connect(self._close_portrait)
            self._portrait_views.append(overlay)
        self._portrait_views[0].setFocus()

    def _validate_portrait(self, map_id):
        if not self._portrait or self._portrait[0] != map_id:
            return
        _, token_id, asset_id = self._portrait
        document = self.service.find_map(map_id)
        token = next((t for t in document.tokens if t.id == token_id), None) if document else None
        try:
            valid = (
                token is not None
                and not token.hidden
                and resolve_token(token, self.cards.get_card(token.card_id)).asset_id == asset_id
                and asset_id in self.resources.assets
            )
        except ValueError:
            valid = False
        if not valid:
            self._close_portrait()

    def _portal_dependents(self, target_id):
        for key in self.windows.window_keys():
            if not key.startswith("map:"):
                continue
            map_id = key[4:]
            document = self.service.find_map(map_id)
            if (
                document
                and map_id != target_id
                and any(p.target_id == target_id for p in document.portals)
            ):
                self._refresh_map(map_id)

    def _portal_choose(self, map_id, x, y, previous=None):
        generation = self.service.core.generation
        dialog = EntityPicker(
            self.queries,
            SimpleNamespace(ref_kind="map", ref_card_type=None),
            self.window,
            current=previous.target_id if previous else None,
        )
        dialog.setWindowTitle("Карта назначения портала")
        accepted = dialog.exec()
        target = dialog.chosen_id
        dialog.deleteLater()
        if not accepted or generation != self.service.core.generation:
            return
        if target == map_id:
            self._error("Выберите другую карту")
            return
        dialog = MapPortalDialog(previous, self.window)
        ok = dialog.exec()
        label, hide_label = dialog.label.text(), dialog.hide_label.isChecked()
        dialog.deleteLater()
        if not ok or generation != self.service.core.generation:
            return
        try:
            self.service.get_map(target)
            if previous:
                current = next(
                    (p for p in self.service.get_map(map_id).portals if p.id == previous.id), None
                )
                if current != previous:
                    raise ValueError("Портал изменён другим представлением")
                value = replace(previous, target_id=target, label=label, hide_label=hide_label)
            else:
                value = MapPortal(target, x, y, label, hide_label=hide_label)
            self.service.put_vector(map_id, value)
            return True
        except ValueError as error:
            self._error(str(error))

    def _portal_edit(self, map_id, key):
        value = next((p for p in self.service.get_map(map_id).portals if p.id == key), None)
        if value:
            self._portal_choose(map_id, value.x, value.y, value)

    def _portal_open(self, map_id, key):
        portal = next((p for p in self.service.get_map(map_id).portals if p.id == key), None)
        if not portal:
            return
        try:
            self.service.get_map(portal.target_id)
        except ValueError:
            self._error("Карта назначения удалена или недоступна. ПКМ портала — перепривязать.")
            return
        self.open_map(portal.target_id)
        if self.presentations:
            self._retarget_presentation(portal.target_id)

    def _retarget_presentation(self, map_id):
        self._close_portrait()
        presentation = next(iter(self.presentations.values()))
        for other in tuple(self.presentations.values()):
            if other is not presentation:
                other.close()
        presentation.view._display_ready = False
        presentation.view._model_ready = False
        presentation.view._source_rect = QRectF()
        if presentation.view._background is not None:
            presentation.view.scene().removeItem(presentation.view._background)
            presentation.view._background = None
        presentation.view.viewport().repaint()
        self.presentations.clear()
        self.presentations[map_id] = presentation
        presentation.map_id = map_id
        presentation.view.measurement = None
        self._refresh_map(map_id)
        viewer = self.windows.find_window("map:" + map_id)
        background = viewer.widget().view._background if viewer else None
        if background:
            presentation.view.set_pyramid(background.pyramid, self.tiles)
            self._refresh_map(map_id)
            viewer.widget().view._publish_camera()

    def _put_vector(self, map_id, value):
        try:
            self.service.put_vector(map_id, value)
            return True
        except ValueError as error:
            self._error(str(error))

    def _transform_token(self, map_id, before, after):
        try:
            self.service.transform_object_token(map_id, before, after)
        except ValueError as error:
            self._error(str(error))

    def _measurement(self, map_id, value, mode):
        windows = [self.windows.find_window(prefix + map_id) for prefix in ("map:", "map-editor:")]
        views = [w.widget().view for w in windows if w]
        if map_id in self.presentations:
            views.append(self.presentations[map_id].view)
        document = self.service.find_map(map_id)
        layers = {v.id: v.visible for v in document.layers} if document else {}
        canonical = {v.id: v for v in document.tokens} if document else {}
        for view in views:
            view.measurement_mode = mode
            view.measurement = value if view.role != "player" else None
            if view.role == "player":
                for item in view._tokens:
                    visible = item.token.layer_id is None or layers.get(item.token.layer_id, False)
                    if value and item.token.id == value[0]:
                        visible = visible and view.public_motion_visible(item, value[1], value[2])
                        if visible:
                            view.measurement = value
                    item.setVisible(visible)
                    if value is None and item.token.id in canonical:
                        token = canonical[item.token.id]
                        item.setPos(token.x, token.y)
            view.viewport().update()

    def _transient(self, map_id, kind, key, x, y, source):
        if kind != "token":
            return
        views = [
            w.widget().view
            for prefix in ("map:", "map-editor:")
            if (w := self.windows.find_window(prefix + map_id))
        ]
        if map_id in self.presentations:
            views.append(self.presentations[map_id].view)
        for view in views:
            if view is source:
                continue
            item = next((i for i in view._tokens if i.token.id == key), None)
            if item:
                if view.role == "player":
                    if view.measurement is None or not item.isVisible():
                        continue
                    _, origin, target = view.measurement
                    if not view.public_motion_visible(item, origin, target):
                        continue
                item.setPos(x, y)

    def _remember_map_camera(self, map_id, widget, editor=False):
        camera = widget.camera_state()
        if map_id in self.service.maps and camera is not None:
            (self._map_editor_ui if editor else self._map_ui)[map_id] = camera

        if not any(self.windows.find_window(prefix + map_id) for prefix in ("map:", "map-editor:")):
            self._compiled_fog.pop(map_id, None)

    def project_root_changed(self):
        self._close_portrait()
        map_ids = {
            key.partition(":")[2] for key in self.windows.window_keys()
            if key.startswith(("map:", "map-editor:"))
        }
        for key in map_ids:
            if self.service.find_map(key) is not None:
                self._refresh_map(key)

    def _refresh_map(self, key):
        self._validate_portrait(key)
        windows = [self.windows.find_window(prefix + key) for prefix in ("map:", "map-editor:")]
        if not any(windows):
            return
        document = self.service.get_map(key)
        cached = self._compiled_fog.get(key)
        if cached is None or cached[0] != document.fog:
            cached = (document.fog, state_path(document.fog))
            self._compiled_fog[key] = cached
        presentation = self.presentations.get(key)
        if presentation:
            presentation.setWindowTitle("Презентация · " + document.title)
            presentation.view.set_annotations(
                document,
                self.cards.get_card,
                self.resources.root,
                self.resources.assets,
                self.media.cached_preview,
                fog_path=cached[1],
            )
        for ids in self._card_maps.values():
            ids.discard(key)
        for ids in self._actor_maps.values():
            ids.discard(key)
        for token in document.tokens:
            self._card_maps.setdefault(token.card_id, set()).add(key)
            if token.actor_id:
                self._actor_maps.setdefault((token.card_id, token.actor_id), set()).add(key)
        project = self.resources
        resolve_participant = cache(self.cards.participant_info)
        portal_labels = {}
        for portal in document.portals:
            target = self.service.find_map(portal.target_id) if not portal.label else None
            portal_labels[portal.id] = portal.label or (
                target.title if target else "Карта назначения недоступна"
            )
        for window in windows:
            if not window:
                continue
            widget = window.widget()
            widget.project_root = project.root
            selected_before = self._selected_token(widget.view)
            widget.view.portal_labels = portal_labels.copy()
            editor = isinstance(widget, MapEditorWidget)
            window.setWindowTitle(("Редактор карты · " if editor else "") + document.title)
            widget.view.set_annotations(
                document,
                self.cards.get_card,
                self.resources.root,
                project.assets,
                self.media.cached_preview,
                fog_path=cached[1],
                participant_resolver=resolve_participant,
            )
            if editor:
                widget.set_document(document)
            else:
                self._update_note_labels(widget.view)
            selected = widget.view.selected_token_id()
            if selected:
                token = next((t for t in document.tokens if t.id == selected), None)
                if (not editor and token and selected_before
                        and token.hidden != selected_before.hidden):
                    self.inspector_context_changed.emit(key)
                if token and token.actor_id:
                    self.update_actor_scale(
                        token.card_id, token.actor_id, document.grid.feet_per_cell
                    )

        viewer = self.windows.find_window("map:" + key)
        if viewer and viewer.widget().view.measurement is not None:
            view = viewer.widget().view
            self._measurement(key, view.measurement, view.measurement_mode)

    @staticmethod
    def _selected_token(view):
        token_id = view.selected_token_id()
        return next((item.token for item in view._tokens if item.token.id == token_id), None)

    def _update_note_labels(self, view):
        labels = {}
        for note in view.vector_notes:
            target = self.note_target_info(note.target_kind, note.target_id)
            label = note.label or (target.title if target else "Документ недоступен")
            if target is None and note.label:
                label += " · документ недоступен"
            labels[note.id] = (label, target is not None)
        view.note_labels = labels

    def _note_references_changed(self, keys, fields):
        if not fields & {"title", "deleted", "created"}:
            return
        for key in self.windows.window_keys():
            if key.startswith("map:") and (window := self.windows.find_window(key)):
                view = window.widget().view
                if any(note.target_id in keys for note in view.vector_notes):
                    self._update_note_labels(view)
                    view.viewport().update()

    def _place_note(self, map_id, x, y, widget):
        generation = self.service.core.generation
        try:
            target = self.request_note_document()
            if (target is None or generation != self.service.core.generation
                    or self.service.find_map(map_id) is None):
                return
            kind, title = target
            note = self.actions.create_map_note(map_id, kind, title, x, y)
            window = self.windows.find_window("map:" + map_id)
            if window and window.widget() is widget:
                widget.tool_state.activate("select")
                widget.vector_tools.select(note)
        except ValueError as error:
            self._error(str(error))

    def _place_text(self, map_id, x, y, widget):
        generation = self.service.core.generation
        text, accepted = QInputDialog.getMultiLineText(
            self.window, "Текст на карте", "Надпись для ведущего", "",
        )
        window = self.windows.find_window("map:" + map_id)
        if (not accepted or generation != self.service.core.generation
                or window is None or window.widget() is not widget):
            return
        try:
            value = MapText(text, x, y)
            if self._put_vector(map_id, value):
                widget.tool_state.activate("select")
                widget.vector_tools.select(value)
        except ValueError as error:
            self._error(str(error))

    def _note_action(self, map_id, key, action):
        document = self.service.find_map(map_id)
        note = next((v for v in document.notes if v.id == key), None) if document else None
        if note is None:
            return
        if action == "open":
            return self.open_note_target(note.target_kind, note.target_id)
        if action == "delete":
            self.service.delete_vector(map_id, key)
            return
        generation = self.service.core.generation
        changes = {}
        try:
            if action == "rebind" and (target := self.choose_note_target(note)):
                changes.update(target_kind=target[0], target_id=target[1])
            elif action == "rename":
                title, accepted = QInputDialog.getText(
                    self.window, "Переименовать маркер", "Подпись", text=note.label,
                )
                if accepted:
                    changes["label"] = title.strip()
            if changes and generation == self.service.core.generation:
                current = self.service.find_map(map_id)
                if current and note in current.notes:
                    self._put_vector(map_id, replace(note, **changes))
                else:
                    self._error("Маркер изменён. Повторите действие.")
        except ValueError as error:
            self._error(str(error))

    @staticmethod
    def _release_inspector_pages(widget):
        for page in (
            widget.tools.context,
            widget.vector_tools.inspector,
            widget.vector_tools.portal_inspector,
            widget.vector_tools.note_inspector,
            widget.vector_tools.text_inspector,
            widget.tools.measurement,
            widget.tools.hidden_token,
        ):
            page.hide()
            page.setParent(widget)

    def show_inspector_context(self, window_key):
        if not window_key or not window_key.startswith("map:"):
            self.show_inspector_control(None)
            return False
        window = self.windows.find_window(window_key)
        if window is None:
            self.show_inspector_control(None)
            return False
        widget = window.widget()
        token = self._selected_token(widget.view) if widget.tool_state.active == "select" else None
        self.show_inspector_control(
            widget.tools.measurement if token and not token.hidden else None
        )
        if widget.tool_state.active == "text":
            self.show_inspector_page(widget.vector_tools.text_inspector)
            return True
        if widget.tool_state.active != "select":
            self.show_inspector_page(widget.tools.context)
            return True
        if page := widget.vector_tools.inspector_page():
            self.show_inspector_page(page)
            return True
        if token and token.hidden:
            self.show_inspector_page(widget.tools.hidden_token)
            return True
        if token and token.actor_id:
            self.show_actor(token.card_id, token.actor_id, widget.view.grid.feet_per_cell)
            return True
        return False

    def focus_token(self, map_id, token_id):
        widget = self.open_map(map_id).widget()
        if widget.tool_state.active != "select":
            widget.tool_state.activate("select")
        widget.view.select_token(token_id)

    def _actor_changed(self, card_id, actor_id, fields):
        try:
            participant = self.cards.participant_info(card_id, actor_id)
        except ValueError:
            return
        for map_id in tuple(self._actor_maps.get((card_id, actor_id), ())):
            for prefix in ("map:", "map-editor:"):
                window = self.windows.find_window(prefix + map_id)
                if window:
                    window.widget().view.refresh_participant(
                        card_id, actor_id, lambda *_: participant
                    )

    def _edit_layer(self, map_id, key, changes):
        try:
            self.service.edit_layer(map_id, key, **changes)
        except ValueError as error:
            self.window.show_notice(str(error))
            self._refresh_map(map_id)

    def _editor_layer_action(self, map_id, action):
        widget = self.open_map_editor(map_id).widget()
        key = widget.active_layer()
        document = self.service.get_map(map_id)
        if action == "add":
            title, ok = QInputDialog.getText(widget, "Новый слой", "Название:")
            if ok and title.strip():
                layer = self.service.add_layer(map_id, title)
                for i in range(widget.layers.count()):
                    if widget.layers.item(i).data(Qt.ItemDataRole.UserRole) == layer.id:
                        widget.layers.setCurrentRow(i)
            return
        layer = next((layer for layer in document.layers if layer.id == key), None)
        if not layer:
            return
        if action in {"up", "down"}:
            position = max(
                0, min(len(document.layers) - 1, layer.position + (1 if action == "up" else -1))
            )
            self.service.move_layer(map_id, key, position)
        elif action == "delete":
            count = sum(o.layer_id == key for o in (*document.objects, *document.tokens))
            if (
                QMessageBox.question(
                    widget,
                    "Удалить слой",
                    f"Удалить слой «{layer.title}» и его объекты ({count})?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                == QMessageBox.StandardButton.Yes
            ):
                self.service.delete_layer(map_id, key, delete_contents=True)

    def _editor_import_asset(self, map_id):
        source = self._image_filename()
        if not source:
            return

        def publish(asset, error):
            if error:
                self._error(error)
                return False
            if map_id not in self.service.maps:
                return False
            card = self.actions.create_object_card(Path(source).stem, asset.id)
            widget = self.open_map_editor(map_id).widget()
            widget.library_search.clear()
            widget.select_library_card(card.id)
            return True

        self.media.import_image(Path(source), publish)

    def asset_size(self, key):
        asset = self.resources.asset(key)
        return self.media.image_size(self.resources.root, asset.path) if asset else None

    def asset_preview(self, key):
        asset = self.resources.asset(key)
        if asset:
            return self.media.cached_preview(self.resources.root, asset.path, edge=128)
        return None

    def asset_path(self, key):
        asset = self.resources.asset(key)
        return asset.path if asset else None

    def _editor_place(self, map_id, layer, card_id, x, y):
        card = self.queries.resolve(card_id, "card", "object")
        size = self.asset_size(card.image_id) if card else None
        if size is None:
            self.window.show_notice("Изображение карточки объекта недоступно")
            return
        scale = 128 / max(size.width(), size.height())
        item = self.service.add_object(
            map_id,
            layer,
            card.image_id,
            x,
            y,
            width=size.width() * scale,
            height=size.height() * scale,
        )
        widget = self.open_map_editor(map_id).widget()
        widget.view.set_tool("select")
        widget.select_object(item.id)

    def _editor_transform(self, map_id, before, after):
        fields = ("x", "y", "width", "height", "rotation")
        try:
            self.service.edit_object(
                map_id, before.id, expected=before,
                **{field: getattr(after, field) for field in fields},
            )
        except ValueError as error:
            self.window.show_notice(str(error))

    def _editor_object_action(self, map_id, key, action, widget):
        try:
            store = self.resources.store
            if store is None:
                return
            if action == "paste":
                copied = self._read_map_object(store.project_id)
                if copied is None:
                    return
                source_map, item = copied
            else:
                item = next((o for o in self.service.get_map(map_id).objects if o.id == key), None)
                if item is None:
                    return
                source_map = map_id
            if action == "copy":
                data = json.dumps({
                    "version": 1, "project_id": store.project_id,
                    "map_id": map_id, "object": asdict(item),
                }).encode("utf-8")
                clipboard_writer().copy("Изображение на карте", typed=(MAP_OBJECT_MIME, data))
            elif action in {"paste", "duplicate"}:
                if self.resources.asset(item.asset_id) is None:
                    raise ValueError("Изображение объекта отсутствует в проекте")
                layer = item.layer_id if source_map == map_id else widget.active_layer()
                offset = min(1e7, 16 / widget.view.transform().m11())
                copied = self.service.duplicate_object(map_id, item, layer, offset)
                widget.view.set_tool("select")
                widget.select_object(copied.id)
                if (selected := widget.view.selected_object()) is not None:
                    widget.view.ensureVisible(selected)
            elif action == "delete":
                self.service.delete_object(map_id, key)
            else:
                widget.select_object(key)
        except ValueError as error:
            self.window.show_notice(str(error))

    @staticmethod
    def _read_map_object(project_id):
        mime = QApplication.clipboard().mimeData()
        if mime is None or not mime.hasFormat(MAP_OBJECT_MIME):
            return None
        raw = mime.data(MAP_OBJECT_MIME)
        try:
            if raw.size() > 4096:
                raise ValueError
            data = json.loads(bytes(raw))
            if (
                type(data) is not dict
                or data.keys() != {"version", "project_id", "map_id", "object"}
                or type(data["version"]) is not int or data["version"] != 1
            ):
                raise ValueError
            validate_id(data["map_id"])
            item = PlacedAssetObject(**data["object"])
        except (TypeError, ValueError, RecursionError):
            raise ValueError("Некорректный объект карты в буфере обмена") from None
        if data["project_id"] != project_id:
            raise ValueError("Объект в буфере обмена принадлежит другому проекту")
        return data["map_id"], item

    def _grid_settings(self, map_id):
        generation = self.service.core.generation
        before = self.service.get_map(map_id).grid
        window = self.windows.find_window(f"map:{map_id}")
        mode = window.widget().view.measurement_mode if window else "grid"
        dialog = MapGridDialog(before, self.window, measurement_mode=mode)
        if dialog.exec() and generation == self.service.core.generation:
            if self.service.get_map(map_id).grid != before:
                self._error("Сетка изменена другим представлением")
            else:
                self.service.edit_map(map_id, grid=dialog.grid(), command="Изменить сетку")
                self._set_measurement_mode(map_id, dialog.measurement_mode_combo.currentData())
        dialog.deleteLater()

    def _set_measurement_mode(self, map_id, mode):
        QSettings().setValue("maps/measurement", mode)
        self._measurement(map_id, None, mode)
        window = self.windows.find_window(f"map:{map_id}")
        if window:
            combo = window.widget().tools.measurement_mode
            with QSignalBlocker(combo):
                combo.setCurrentIndex(combo.findData(mode))

    def _move_token(self, map_id, token_id, x, y, view):
        window = self.windows.find_window(f"map:{map_id}")
        document = self.service.maps.get(map_id)
        if (
            window is None
            or window.widget().view is not view
            or document is None
            or not any(token.id == token_id for token in document.tokens)
        ):
            return
        self.service.move_token(map_id, token_id, x, y, bounds=(view.map_width, view.map_height))
        token = next(token for token in self.service.get_map(map_id).tokens if token.id == token_id)
        for item in view._tokens:
            if item.token.id == token_id:
                item.setPos(token.x, token.y)

    def _image_filename(self):
        filename, _ = QFileDialog.getOpenFileName(
            self.window,
            "Изображение токена",
            "",
            "Изображения (*.png *.jpg *.jpeg *.webp *.bmp *.gif)",
        )
        return filename

    def _is_card(self, key):
        try:
            return self.service.core.entities.get(key).kind == "card"
        except ValueError:
            return False

    def card_changed(self, key, fields=None):
        for map_id in tuple(self._card_maps.get(key, ())):
            if self.service.find_map(map_id) is not None:
                self._refresh_map(map_id)

    def _add_token(self, map_id, x, y):
        generation = self.service.core.generation
        picker = EntityPicker(
            self.queries, SimpleNamespace(ref_kind="card"), self.window, click=True,
            card_types=self.token_card_types,
            create_label="Новая карточка…",
        )
        picker.setWindowTitle("Добавить токен")
        result, key = picker.exec(), picker.chosen_id
        picker.deleteLater()
        if not result or generation != self.service.core.generation:
            return
        try:
            x, y = max(0, x), max(0, y)
            if result == EntityPicker.CREATE:
                creation = self.request_card_creation(self.window)
                if creation is not None and generation == self.service.core.generation:
                    self.create_card_token(
                        map_id, None, creation.title, x, y, card_type=creation.card_type,
                        player=creation.player, initial_fields=creation.fields, reveal=True,
                    )
                return
            card = self.cards.get_card(key)
            actor_id, accepted = self.choose_token_actor(card)
            if not accepted or generation != self.service.core.generation:
                return
            if self.service.find_map(map_id) is not None:
                token = self.service.add_token(map_id, key, x, y, actor_id=actor_id)
                self._select_new_token(map_id, token.id, center=True)
        except ValueError as error:
            self._error(str(error))

    def _drop_card(self, map_id, card_id, x, y):
        try:
            token = self.service.add_token(map_id, card_id, x, y)
        except ValueError as error:
            self._error(str(error))
            return
        self._select_new_token(map_id, token.id)

    def _select_new_token(self, map_id, token_id, *, center=False):
        window = self.windows.find_window(f"map:{map_id}")
        if window:
            viewer = window.widget()
            viewer.tool_state.activate("select")
            viewer.view.select_token(token_id, center=center)

    def create_card_token(
        self, map_id, source, title, x, y, *, card_type="character", player=False,
        initial_fields=None, reveal=False,
    ):
        self.cards.prepare_card(title, card_type=card_type, initial_fields=initial_fields)
        self.service.get_map(map_id)

        def publish(asset, error):
            if error:
                self._error(error)
                return False
            if map_id not in self.service.maps:
                return False
            token = self.actions.create_card_placement(
                map_id,
                title,
                x,
                y,
                card_type=card_type,
                asset_id=asset.id if asset else None,
                player=player,
                initial_fields=initial_fields,
            )
            self._select_new_token(map_id, token.id)
            if reveal:
                self.show_created_card(token.card_id)
            return True

        if source is None:
            publish(None, None)
        else:
            self.media.import_image(source, publish)

    def _token_action(self, map_id, token_id, action):
        try:
            document = self.service.get_map(map_id)
        except ValueError:
            return
        token = next((t for t in document.tokens if t.id == token_id), None)
        if token is None:
            return
        if action == "delete":
            self.service.delete_token(map_id, token_id)
        elif action == "portrait":
            self._show_portrait(map_id, token)
        elif action in {"reset_placement_size", "reset_card_size"}:
            self._reset_token_size(map_id, token, action)
        elif action in {"hide", "show", "kill", "revive"}:
            changes = {
                "hide": ("Скрыть токен", {"hidden": True}),
                "show": ("Показать токен", {"hidden": False}),
                "kill": ("Убить", {"dead": True}),
                "revive": ("Оживить", {"dead": False}),
            }
            title, fields = changes[action]
            if "dead" not in fields or token.actor_id:
                self.service.edit_token(map_id, token.id, command=title, **fields)
        elif action == "copy":
            try:
                self.actions.copy_token(map_id, token_id)
            except ValueError as error:
                self._error(str(error))
        elif action == "inventory":
            if token.actor_id is not None:
                self.open_participant_inventory(token.card_id, token.actor_id)
        elif action == "open":
            try:
                self.cards.get_card(token.card_id)
            except ValueError:
                self._error("Карточка размещения отсутствует")
                return
            if token.actor_id and self.open_participant:
                self.open_participant(token.card_id, token.actor_id)
            else:
                self.open_card(token.card_id)

    def _reset_token_size(self, map_id, token, action):
        try:
            card = self.cards.get_card(token.card_id)
            size = resolve_token(token, card)
            if action == "reset_placement_size":
                if size.placement_size_override:
                    self.service.edit_token(
                        map_id, token.id, cells_w=None, cells_h=None,
                        command="Сбросить размер размещения",
                    )
                return
            if not size.card_size_override:
                return
            generation = self.service.core.generation
            accepted = QMessageBox.question(
                self.window,
                "Сбросить размер базовой карточки",
                "Ручной размер базовой карточки будет сброшен на всех картах. "
                "Явные размеры отдельных размещений сохранятся.",
            ) == QMessageBox.StandardButton.Yes
            if accepted and generation == self.service.core.generation:
                self.cards.clear_card_token_size(card)
        except ValueError as error:
            self._error(str(error))
