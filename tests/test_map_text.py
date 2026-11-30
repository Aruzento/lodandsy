from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QPainterPath
from PySide6.QtWidgets import QInputDialog, QMenu

from lodandsy.domain.map_document import MapShape, MapText
from lodandsy.ui.map_vectors import TEXT_COLORS, text_geometry
from tests.test_map_presentation import render
from tests.test_map_token_resize import world_mouse
from tests.test_map_tokens_grid import open_map

pytest_plugins = ["tests.project_fixture"]

LEFT = Qt.MouseButton.LeftButton
PRESS = QEvent.Type.MouseButtonPress
MOVE = QEvent.Type.MouseMove
RELEASE = QEvent.Type.MouseButtonRelease


def test_map_text_uses_inspector_and_shared_undo(project, tmp_path, qtbot, monkeypatch):
    app, projects = project
    document, viewer = open_map(app, projects, tmp_path, qtbot)
    view, tools, service = viewer.view, viewer.vector_tools, app.maps_service
    stack = service.undo_stack(document.id)
    index = stack.index()
    inspector = app.window.inspector_panel
    entities = app.core.entities.summaries()
    monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *args: ("Отмена", False))
    viewer.tools.actions["text"].trigger()
    assert inspector.pages.currentWidget() is tools.text_inspector
    assert tools.text_picker.count() == 1
    assert not viewer.tools.actions["text"].icon().isNull()
    point = view.mapFromScene(QPointF(100, 100))
    qtbot.mouseClick(view.viewport(), LEFT, pos=point)
    assert not service.get_map(document.id).texts and stack.index() == index
    monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *args: ("Засада\nУ моста", True))
    qtbot.mouseClick(view.viewport(), LEFT, pos=point)
    first, = service.get_map(document.id).texts
    assert first.text == "Засада\nУ моста" and first.color == "violet"
    assert view.tool_state.active == "select" and tools.selected == first.id
    assert app.core.entities.summaries() == entities
    assert inspector.pages.currentWidget() is tools.text_inspector
    assert tools.text_edit.toPlainText() == first.text and stack.index() == index + 1
    tools.text_edit.setPlainText("Путь\nв обход")
    tools.text_size.setValue(32)
    tools.text_color.setCurrentIndex(tools.text_color.findData("turquoise"))
    tools.text_apply.click()
    edited, = service.get_map(document.id).texts
    assert edited == replace(first, text="Путь\nв обход", size=32, color="turquoise")
    assert stack.index() == index + 2
    stack.undo()
    assert tools.text_edit.toPlainText() == first.text
    stack.redo()
    assert tools.text_color.currentData() == "turquoise"
    view.resetTransform()
    view.scale(1.4, 1.4)
    view.centerOn(edited.x, edited.y)
    bounds = text_geometry(view, edited)[2]
    center = bounds.center()
    end = center + QPointF(36.25, 21.5)
    serial = app.core.serial
    world_mouse(view, PRESS, center)
    world_mouse(view, MOVE, end)
    assert tools.preview != edited
    assert app.core.serial == serial and stack.index() == index + 2
    qtbot.keyClick(view, Qt.Key.Key_Escape)
    world_mouse(view, RELEASE, end)
    assert service.get_map(document.id).texts == (edited,)
    world_mouse(view, PRESS, center)
    world_mouse(view, MOVE, end)
    world_mouse(view, RELEASE, end)
    moved, = service.get_map(document.id).texts
    assert moved.x == pytest.approx(edited.x + 36.25)
    assert moved.y == pytest.approx(edited.y + 21.5)
    assert stack.index() == index + 3

    original_rect = text_geometry(view, moved)[2]
    corner = original_rect.bottomRight()
    end = corner + QPointF(original_rect.width() / 2, original_rect.height() / 3)
    world_mouse(view, PRESS, corner)
    world_mouse(view, MOVE, end)
    assert tools.preview.size == pytest.approx(48)
    world_mouse(view, RELEASE, end)
    resized, = service.get_map(document.id).texts
    new_rect = text_geometry(view, resized)[2]
    assert new_rect.width() / new_rect.height() == pytest.approx(
        original_rect.width() / original_rect.height(),
    )
    assert tools.text_size.value() == 48 and stack.index() == index + 4
    qtbot.keyClick(view, Qt.Key.Key_Delete)
    assert not service.get_map(document.id).texts
    stack.undo()
    assert service.get_map(document.id).texts == (resized,)

    class DeleteMenu(QMenu):
        def exec(self, *_):
            action, = self.actions()
            assert action.text() == "Удалить надпись"
            return action

    monkeypatch.setattr("lodandsy.ui.map_vectors.QMenu", DeleteMenu)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton,
                     pos=view.mapFromScene(new_rect.center()))
    assert not service.get_map(document.id).texts


def test_locked_map_text_passes_hit_tests_and_stays_private_above_fog(
    project, tmp_path, qtbot, monkeypatch,
):
    app, projects = project
    document, viewer = open_map(app, projects, tmp_path, qtbot)
    view, tools, service = viewer.view, viewer.vector_tools, app.maps_service
    text = MapText("Секретная надпись\nТолько ведущему", 85, 90)
    service.put_vector(document.id, text)
    bounds = text_geometry(view, text)[2]
    click = bounds.center()
    card = app.create_card("Страж", card_type="character")
    token = app.actions.place_card(document.id, card.id, click.x(), click.y())
    fog = QPainterPath()
    fog.addRect(QRectF(0, 0, 500, 400))
    service.edit_fog(document.id, fog, erase=False)
    tools.select(text)
    tools.text_lock.setChecked(True)
    locked = replace(text, locked=True)
    assert service.get_map(document.id).texts == (locked,)
    assert tools.selected is None
    qtbot.mouseClick(view.viewport(), LEFT, pos=view.mapFromScene(click))
    assert view.selected_token_id() == token.id and tools.selected is None

    point = QPointF(bounds.right() - 10, bounds.bottom() - 10)
    shape = MapShape("circle", ((9, 0),), x=point.x(), y=point.y())
    service.put_vector(document.id, shape)
    qtbot.mouseClick(view.viewport(), LEFT, pos=view.mapFromScene(point))
    assert tools.selected == shape.id
    service.delete_vector(document.id, shape.id)

    class UnexpectedMenu(QMenu):
        def exec(self, *_):
            pytest.fail("A locked text opened a context menu")

    monkeypatch.setattr("lodandsy.ui.map_vectors.QMenu", UnexpectedMenu)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=view.mapFromScene(point))
    assert service.get_map(document.id).texts == (locked,)
    viewer.tools.actions["text"].trigger()
    pick = tools.text_picker.findData(text.id)
    assert pick >= 0
    tools.text_picker.setCurrentIndex(pick)
    tools.text_picker.activated.emit(pick)
    assert tools.selected == text.id and tools.text_lock.isChecked()
    tools.text_lock.setChecked(False)
    assert service.get_map(document.id).texts == (text,)
    service.undo_stack(document.id).undo()
    assert service.get_map(document.id).texts == (locked,)

    view.resetTransform()
    view.centerOn(click)
    view.fog_opacity = 1.0
    player = app.maps.open_presentation(document.id)
    qtbot.waitUntil(lambda: player.view._display_ready)
    assert not player.view.vector_texts
    gm_image = render(view)
    rect = view.mapFromScene(bounds).boundingRect().intersected(gm_image.rect())
    assert any(gm_image.pixelColor(x, y).name() == TEXT_COLORS["violet"][1]
               for x in range(rect.left(), rect.right()) for y in range(rect.top(), rect.bottom()))
    player_image = render(player.view)
    assert player_image.pixelColor(player_image.rect().center()).name() == "#000000"
    editor = app.maps.open_map_editor(document.id).widget()
    assert not editor.view.vector_texts
    other = service.create_map("Другая карта", document.asset_id)
    other_window = app.maps.open_map(other.id)
    other_window.dock.tabWidget().clicked.emit()
    neighbor = other_window.widget()
    qtbot.waitUntil(neighbor.tools.actions["text"].isEnabled)
    neighbor.tools.actions["text"].trigger()
    inspector = app.window.inspector_panel
    assert inspector.pages.currentWidget() is neighbor.vector_tools.text_inspector
    assert neighbor.vector_tools.text_picker.findData(text.id) == -1
    app.maps.open_map(document.id).dock.tabWidget().clicked.emit()
    assert inspector.pages.currentWidget() is tools.text_inspector
    assert projects.save_current()
    root = projects.store.root
    assert projects.create_project(tmp_path / "another", preserve_current=False)
    projects.open_project(root)
    assert service.get_map(document.id).texts == (locked,)
