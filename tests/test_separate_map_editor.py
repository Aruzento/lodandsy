import json
from dataclasses import replace
from uuid import uuid4

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QContextMenuEvent, QTransform
from PySide6.QtWidgets import QApplication, QGraphicsItem, QMenu

from lodandsy.application.clipboard import clipboard_writer
from lodandsy.application.maps_controller import MAP_OBJECT_MIME
from lodandsy.application.sqlite_project_store import SQLiteProjectStore
from lodandsy.application.workspace_state import capture_workspace, restore_workspace
from lodandsy.ui.map_vectors import rotation_handle
from tests.test_map_token_resize import world_mouse
from tests.test_map_tokens_grid import open_map

pytest_plugins = ["tests.project_fixture"]

PRESS = QEvent.Type.MouseButtonPress
MOVE = QEvent.Type.MouseMove
RELEASE = QEvent.Type.MouseButtonRelease
ALT = Qt.KeyboardModifier.AltModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier
CTRL = Qt.KeyboardModifier.ControlModifier


def test_separate_editor_shared_map_independent_camera_and_current_payload(
    project, qtbot, tmp_path
):
    app, project = project
    app.window.show()
    document, viewer = open_map(app, project, tmp_path, qtbot)
    window = app.maps.open_map_editor(document.id)
    editor = window.widget()
    editor.view.set_tool("place")
    qtbot.keyPress(editor.view, Qt.Key.Key_Space)
    assert editor.view.tool == "pan"
    qtbot.keyRelease(editor.view, Qt.Key.Key_Space)
    assert editor.view.tool == "place"
    qtbot.keyClick(editor.view, Qt.Key.Key_Escape)
    assert editor.view.tool == "select"
    assert app.maps.open_map_editor(document.id) is window
    assert (
        viewer.view is not editor.view
        and editor.view.role == "editor"
        and viewer.view.role == "viewer"
    )
    assert not hasattr(viewer, "edit_mode") and not hasattr(document.grid, "snap")
    assert editor.view._background.pyramid is viewer.view._background.pyramid
    layer = app.maps_service.add_layer(document.id, "Decor")
    card = app.create_card("Character", card_type="character")
    token = app.maps_service.add_token(document.id, card.id, 113.25, 137.75)
    app.maps_service.move_token(document.id, token.id, 191.25, 187.75)
    assert app.maps_service.get_map(document.id).tokens[0].x == 191.25
    assert not (editor.view._tokens[0].flags() & QGraphicsItem.GraphicsItemFlag.ItemIsMovable)
    decoration = app.actions.create_object_card("Decor", document.asset_id)
    app.maps._editor_place(document.id, layer.id, decoration.id, 100, 100)
    item = app.maps_service.get_map(document.id).objects[0]
    assert item.id in viewer.view._objects and item.id in editor.view._objects
    editor.controls["width"].setValue(180)
    editor.controls["rotation"].setValue(30)
    editor._apply_properties()
    assert app.maps_service.get_map(document.id).objects[0].width == 180
    assert viewer.view._objects[item.id].rotation() == 30
    app.maps_service.edit_layer(document.id, layer.id, visible=False)
    assert not viewer.view._objects[item.id].isVisible()
    app.maps_service.edit_layer(document.id, layer.id, visible=True)
    before = viewer.camera_state()
    editor.view.scale(1.7, 1.7)
    editor.view.centerOn(250, 180)
    assert viewer.camera_state() == before
    app.maps_service.delete_object(document.id, item.id)
    app.maps_service.undo_stack(document.id).undo()
    assert item.id in editor.view._objects
    saved = capture_workspace(app)
    assert "map-editor:" + document.id in saved["documents"]
    app.window_manager.close_window("map-editor:" + document.id)
    restore_workspace(app, saved)
    assert app.window_manager.find_window("map-editor:" + document.id)
    assert project.save_current()
    backup = tmp_path / "backup.lodbackup"
    project.store.backup(backup)
    restored = SQLiteProjectStore.restore(backup, tmp_path / "restored")
    assert restored.load().maps == project.store.load().maps
    restored.close()
    app.actions.delete_entity(document.id)
    assert not app.window_manager.find_window("map:" + document.id)
    assert not app.window_manager.find_window("map-editor:" + document.id)


def test_editor_rotates_new_object_then_moves_and_cancels_stale_gestures(project, qtbot, tmp_path):
    app, projects = project
    app.window.show()
    document, viewer = open_map(app, projects, tmp_path, qtbot)
    service = app.maps_service
    editor = app.maps.open_map_editor(document.id).widget()
    view = editor.view
    decoration = app.actions.create_object_card("Декорация", document.asset_id)
    view.set_tool("place")
    editor.select_library_card(decoration.id)
    point = QPointF(180, 120)
    world_mouse(view, PRESS, point)
    world_mouse(view, RELEASE, point)
    placed, = service.get_map(document.id).objects
    assert view.tool == "select" and view.selected_object().value == placed
    assert not service.get_map(document.id).tokens
    player = app.maps.open_presentation(document.id)
    qtbot.waitUntil(lambda: player.view._display_ready)
    app.maps.open_map_editor(document.id)
    view.resetTransform()
    item = view.selected_object()
    pivot = item.boundingRect().center()
    center = item.mapToScene(pivot)
    view.centerOn(center)
    start = rotation_handle(view, item.sceneTransform(), item.boundingRect())
    end = center + QTransform().rotate(37).map(start - center)
    stack = service.undo_stack(document.id)
    index, serial = stack.index(), app.core.serial
    world_mouse(view, PRESS, start)
    world_mouse(view, MOVE, end)
    assert item.transform_preview.rotation == pytest.approx(37)
    assert editor.controls["rotation"].value() == 37
    assert service.get_map(document.id).objects == (placed,)
    assert viewer.view._objects[placed.id].rotation() == 0
    assert player.view._objects[placed.id].rotation() == 0
    assert stack.index() == index and app.core.serial == serial
    qtbot.keyPress(view, Qt.Key.Key_Shift)
    assert editor.controls["rotation"].value() == 30
    world_mouse(view, RELEASE, end, SHIFT)
    qtbot.keyRelease(view, Qt.Key.Key_Shift)
    rotated, = service.get_map(document.id).objects
    assert rotated.rotation == 30 and stack.index() == index + 1
    assert item.mapToScene(pivot) == center
    for remote_view in (viewer.view, player.view):
        remote = remote_view._objects[placed.id]
        assert remote.rotation() == 30 and remote.transform_preview is None
        assert not remote.flags() & QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
    stack.undo()
    assert service.get_map(document.id).objects == (placed,)
    stack.redo()
    assert service.get_map(document.id).objects == (rotated,)

    displacement = QPointF(29.25, 12.125)
    world_mouse(view, PRESS, center)
    world_mouse(view, MOVE, center + displacement)
    assert editor.controls["x"].value() == pytest.approx(rotated.x + displacement.x(), abs=0.01)
    qtbot.keyClick(view, Qt.Key.Key_Escape)
    world_mouse(view, RELEASE, center + displacement)
    assert service.get_map(document.id).objects == (rotated,)
    assert item.transform_preview is None and stack.index() == index + 1
    world_mouse(view, PRESS, center)
    world_mouse(view, MOVE, center + displacement)
    qtbot.keyPress(view, Qt.Key.Key_Space)
    assert view.tool == "pan" and item.transform_preview is None
    qtbot.keyRelease(view, Qt.Key.Key_Space)
    world_mouse(view, RELEASE, center + displacement)
    assert view.tool == "select" and stack.index() == index + 1

    world_mouse(view, PRESS, center)
    world_mouse(view, MOVE, center + displacement)
    service.edit_object(document.id, placed.id, z=11)
    assert item.transform_preview is None
    world_mouse(view, RELEASE, center + displacement)
    assert service.get_map(document.id).objects == (replace(rotated, z=11),)
    assert stack.index() == index + 2

    world_mouse(view, PRESS, center)
    world_mouse(view, MOVE, center + displacement)
    world_mouse(view, RELEASE, center + displacement)
    moved, = service.get_map(document.id).objects
    assert (moved.x, moved.y) == pytest.approx((rotated.x + 29.25, rotated.y + 12.125))
    assert stack.index() == index + 3
    assert viewer.view._objects[moved.id].pos() == item.pos()
    assert player.view._objects[moved.id].pos() == item.pos()


@pytest.mark.parametrize(
    "modifiers,zoom", [(Qt.KeyboardModifier.NoModifier, 0.85), (ALT, 1.2),
                       (SHIFT, 1.4), (ALT | SHIFT, 0.9)],
)
def test_editor_resizes_rotated_object_using_fixed_anchor(
    project, qtbot, tmp_path, modifiers, zoom,
):
    app, projects = project
    document, _ = open_map(app, projects, tmp_path, qtbot)
    service = app.maps_service
    editor = app.maps.open_map_editor(document.id).widget()
    view = editor.view
    layer = document.layers[0].id
    value = service.add_object(document.id, layer, document.asset_id, 160.123, 110.555, 80, 60)
    service.edit_object(document.id, value.id, rotation=27)
    editor.select_object(value.id)
    item = view.selected_object()
    rect, matrix = item.boundingRect(), item.sceneTransform()
    view.resetTransform()
    view.scale(zoom, zoom)
    view.centerOn(matrix.map(rect.center()))
    corner = rect.bottomRight()
    anchor = rect.center() if modifiers & SHIFT else rect.topLeft()
    end = anchor + QPointF((corner.x() - anchor.x()) * 1.4, (corner.y() - anchor.y()) * 1.2)
    stack = service.undo_stack(document.id)
    index = stack.index()
    world_mouse(view, PRESS, matrix.map(corner), modifiers)
    world_mouse(view, MOVE, matrix.map(end), modifiers)
    assert item.value.width == 80 and stack.index() == index
    world_mouse(view, RELEASE, matrix.map(end), modifiers)
    resized, = service.get_map(document.id).objects
    assert resized.width == pytest.approx(112)
    assert resized.height == pytest.approx(84 if modifiers & ALT else 72)
    new_rect = item.boundingRect()
    new_anchor = new_rect.center() if modifiers & SHIFT else new_rect.topLeft()
    fixed = item.mapToScene(new_anchor) - matrix.map(anchor)
    assert fixed.manhattanLength() == pytest.approx(0)
    assert stack.index() == index + 1 and resized.rotation == 27
    editor.controls["z"].setValue(6)
    editor._apply_properties()
    assert service.get_map(document.id).objects[0] == replace(resized, z=6)
    stack.undo()
    stack.undo()
    assert service.get_map(document.id).objects == (replace(value, rotation=27),)
    stack.redo()
    assert service.get_map(document.id).objects == (resized,)


def test_editor_copy_paste_duplicate_stays_in_project_and_uses_target_layer(
    project, qtbot, tmp_path, monkeypatch,
):
    app, projects = project
    app.window.show()
    document, _ = open_map(app, projects, tmp_path, qtbot)
    service = app.maps_service
    first_layer = document.layers[0].id
    alternate = service.add_layer(document.id, "Другой слой")
    added = service.add_object(document.id, first_layer, document.asset_id, 120, 100, 98.13, 51.89)
    service.edit_object(document.id, added.id, rotation=26, z=23)
    original, = service.get_map(document.id).objects
    file_paths = set(projects.store.root.joinpath("assets").iterdir())
    editor = app.maps.open_map_editor(document.id).widget()
    view = editor.view
    editor.layers.setCurrentRow(0)
    assert editor.active_layer() == alternate.id
    editor.select_object(original.id)
    view.setFocus()

    def hotkey(key):
        qtbot.keyClick(view, key, CTRL)

    clipboard = QApplication.clipboard()
    try:
        with qtbot.waitSignal(clipboard_writer().message, timeout=10000) as copied:
            hotkey(Qt.Key.Key_C)
        assert copied.args == ["Скопировано"]
        payload = bytes(clipboard.mimeData().data(MAP_OBJECT_MIME))
        hotkey(Qt.Key.Key_V)
        pasted = view.selected_object().value
        assert pasted.layer_id == first_layer and pasted.id != original.id
        assert pasted.x > original.x and pasted.y > original.y
        hotkey(Qt.Key.Key_D)
        first = view.selected_object().value
        hotkey(Qt.Key.Key_D)
        second = view.selected_object().value
        assert len({original.id, first.id, second.id, pasted.id}) == 4
        for copy in (pasted, first, second):
            assert replace(copy, id=original.id, x=original.x, y=original.y) == original
        assert second.x > first.x > pasted.x
        stack = service.undo_stack(document.id)
        stack.undo()
        assert service.get_map(document.id).objects == (original, pasted, first)
        stack.redo()
        assert service.get_map(document.id).objects[-1] == second
        assert set(projects.store.root.joinpath("assets").iterdir()) == file_paths

        class ObjectMenu(QMenu):
            def exec(self, _):
                assert [a.text() for a in self.actions()][1:4] == [
                    "Копировать объект", "Вставить объект", "Дублировать объект",
                ]
                self.actions()[3].trigger()

        menu_point = view.mapFromScene(view._objects[second.id].mapToScene(QPointF(49, 25)))
        monkeypatch.setattr("lodandsy.ui.map_editor.QMenu", ObjectMenu)
        view.contextMenuEvent(QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, menu_point, view.viewport().mapToGlobal(menu_point),
        ))
        assert len(service.get_map(document.id).objects) == 5

        another = service.create_map("Вторая карта", document.asset_id)
        target = service.add_layer(another.id, "Слой назначения")
        other_editor = app.maps.open_map_editor(another.id).widget()
        other_editor.layers.setCurrentRow(0)
        other_editor.view.setFocus()
        qtbot.keyClick(other_editor.view, Qt.Key.Key_V, CTRL)
        across, = service.get_map(another.id).objects
        assert other_editor.view.selected_object().value == across
        assert across.layer_id == target.id
        assert replace(across, id=original.id, x=original.x, y=original.y,
                       layer_id=first_layer) == original
        assert not app.cards.all() and not service.get_map(another.id).tokens
        service.edit_layer(another.id, target.id, visible=False)
        qtbot.keyClick(other_editor.view, Qt.Key.Key_V, CTRL)
        assert service.get_map(another.id).objects == (across,)
        service.edit_layer(another.id, target.id, visible=True)
        transfer = json.loads(payload)
        transfer["project_id"] = str(uuid4())
        with qtbot.waitSignal(clipboard_writer().message, timeout=10000) as confirmed:
            clipboard_writer().copy("Другой проект", typed=(
                MAP_OBJECT_MIME, json.dumps(transfer).encode(),
            ))
        assert confirmed.args == ["Скопировано"]
        qtbot.keyClick(other_editor.view, Qt.Key.Key_V, CTRL)
        assert service.get_map(another.id).objects == (across,)
        assert set(projects.store.root.joinpath("assets").iterdir()) == file_paths

        search = other_editor.library_search
        search.setText("Текст для копирования")
        search.selectAll()
        search.setFocus()
        with qtbot.assertNotEmitted(other_editor.view.object_action):
            qtbot.keyClick(search, Qt.Key.Key_C, CTRL)
            qtbot.keyClick(search, Qt.Key.Key_V, CTRL)
            qtbot.keyClick(search, Qt.Key.Key_D, CTRL)
        assert service.get_map(another.id).objects == (across,)
    finally:
        clipboard.clear()

    root = projects.store.root
    assert projects.save_current()
    saved = projects.store.load().maps
    assert projects.create_project(tmp_path / "other", preserve_current=False)
    projects.open_project(root)
    assert projects.store.load().maps == saved
