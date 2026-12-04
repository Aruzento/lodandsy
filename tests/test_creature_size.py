import json
from contextlib import closing
from dataclasses import replace

import pytest
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainterPath
from PySide6.QtWidgets import QMessageBox

from lodandsy.application.card_payload_codec import decode_card, encode_card
from lodandsy.application.sqlite_project_store import (
    ProjectError,
    SQLiteProjectStore,
    connect_database,
)
from lodandsy.domain.actor_state import ActorRef
from lodandsy.domain.card import Card, Portrait
from lodandsy.domain.card_schema import available_fields, permitted_fields
from lodandsy.domain.map_document import MapGrid, TokenInstance, resolve_token
from tests.test_map_tokens_grid import open_map

pytest_plugins = ["tests.project_fixture"]


@pytest.mark.parametrize("kind", ["character", "creature"])
@pytest.mark.parametrize(
    "size,feet",
    [("tiny", 2.5), ("small", 5), ("medium", 5), ("large", 10), ("huge", 15), ("gargantuan", 20)],
)
def test_category_uses_map_calibration_and_never_materializes_dimensions(kind, size, feet):
    card = Card("Участник", card_type=kind)
    assert card.value("creature_size") == "medium"
    card = card.with_fields({"creature_size": size})
    token = TokenInstance(card.id, 100, 100)
    for scale, expected in ((None, feet / 5), (10, feet / 10), (2.5, feet / 2.5)):
        projected = resolve_token(token, card, feet_per_cell=scale)
        assert projected.cells_w == projected.cells_h == expected
        assert not projected.card_size_override and not projected.placement_size_override
    assert token.cells_w is None and token.cells_h is None


def test_typed_card_field_and_version_contract():
    legacy = Card("Участник", card_type="character")
    assert "creature_size" not in permitted_fields(legacy.card_type, "actor")
    assert "token_cells_w" not in {f.key for f in available_fields(legacy)}
    for wrong in ("huge-ish", "", None, 2):
        with pytest.raises(ValueError):
            legacy.with_fields({"creature_size": wrong})
    for kind in ("object", "item", "note"):
        card = Card("Декор", card_type=kind).with_fields({"token_cells_w": 3})
        with pytest.raises(ValueError):
            card.with_fields({"creature_size": "tiny"})
        rendered = resolve_token(TokenInstance(card.id, 100, 100), card, feet_per_cell=10)
        assert (rendered.cells_w, rendered.cells_h) == (3, 1)

    categorized = legacy.with_fields({"creature_size": "tiny"})
    assert [record.payload().version for record in (legacy, categorized)] == [8, 9]
    for source in (legacy, categorized):
        version, data = encode_card(source)
        assert decode_card(source.title, source.id, None, version, data) == source
        with pytest.raises(ValueError, match="версии карточки"):
            decode_card(source.title, source.id, None, 17 - version, data)
        with pytest.raises(ValueError, match="Unsupported Card payload version"):
            decode_card(source.title, source.id, None, 10, data)


def test_sheet_updates_player_and_npc_projection_on_multiple_maps(project, tmp_path, qtbot):
    app, projects = project
    app.window.show()
    document, viewer = open_map(app, projects, tmp_path, qtbot)
    maps = app.maps_service
    maps.edit_map(document.id, grid=MapGrid(False, 40, feet_per_cell=5))
    other = maps.create_map("Вторая карта", document.asset_id)
    maps.edit_map(other.id, grid=MapGrid(True, 80, feet_per_cell=10))
    character = app.create_card("Игрок", card_type="character", player=True)
    app.cards_service.update_card(
        character.id, portrait=Portrait(document.asset_id, (0, 0, .5, .5)),
    )
    creature = app.create_card("Существо", card_type="creature")
    first = app.actions.place_card(document.id, character.id, 200, 150)
    second = app.actions.place_card(other.id, character.id, 100, 150)
    npc = app.actions.place_card(document.id, creature.id, 360, 250)
    actor = ActorRef(character.id, first.actor_id)
    app.cards_service.update_actor(actor, {"hp_current": 2})
    before_actor = app.cards_service.get_actor(actor)
    other_viewer = app.maps.open_map(other.id).widget()
    sheet = app.card_views.open_game_sheet(character.id).widget().game_sheet
    control = sheet.controls["creature_size"]
    assert control.currentData() == "medium" and control.currentText() == "Средний"
    app.maps.open_map(document.id)
    public = app.maps.open_presentation(document.id).view
    qtbot.waitUntil(lambda: public._display_ready)
    view = viewer.view
    assert view._tokens[0].boundingRect().width() == 40

    control.setCurrentIndex(control.findData("tiny"))
    assert view._tokens[0].boundingRect().width() == 20
    assert public._tokens[0].boundingRect().width() == 20
    assert other_viewer.view._tokens[0].boundingRect().width() == 20
    assert view._tokens[0].presentation.crop == (0, 0, .5, .5)
    assert public._tokens[0].presentation.asset_id == document.asset_id
    assert second.actor_id == first.actor_id

    fog = QPainterPath()
    fog.addRect(QRectF(240, 145, 15, 20))
    maps.edit_fog(document.id, fog)
    assert view.public_motion_visible(view._tokens[0], (200, 150), (200, 165))
    control.setCurrentIndex(control.findData("huge"))
    item = view._tokens[0]
    assert item.boundingRect().width() == public._tokens[0].boundingRect().width() == 120
    assert other_viewer.view._tokens[0].boundingRect().width() == 120
    assert (item.x(), item.y()) == (first.x, first.y)
    assert not view.public_motion_visible(item, (200, 150), (200, 165))
    assert app.cards_service.read_effective(actor, "creature_size").value == "huge"
    assert app.cards_service.get_actor(actor) == before_actor
    sheet.context.setCurrentIndex(sheet.context.findData(first.actor_id))
    assert control.currentData() == "huge" and not control.isEnabled()

    # Drag from within the new radius, outside the previous Medium token.
    start = view.mapFromScene(238, 150)
    end = view.mapFromScene(258, 175)
    qtbot.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
    assert item.isSelected()
    qtbot.mouseMove(view.viewport(), pos=end, delay=20)
    qtbot.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
    qtbot.waitUntil(lambda: maps.get_map(document.id).tokens[0].x != first.x)
    assert view._tokens[0].x() == pytest.approx(220, abs=2)
    assert maps.get_map(document.id).tokens[0].cells_w is None

    maps.edit_token(document.id, npc.id, hidden=True, dead=True)
    app.cards_service.update_card_fields(creature.id, {"creature_size": "large"})
    npc_item = view._tokens[1]
    assert npc_item.token.hidden and npc_item.token.dead and npc_item.boundingRect().width() == 80
    assert [item.token.id for item in public._tokens] == [first.id]
    maps.edit_token(document.id, npc.id, hidden=False)
    assert public._tokens[1].token.dead and public._tokens[1].boundingRect().width() == 80


def test_legacy_overrides_keep_per_axis_precedence_and_can_be_reset(
    project, tmp_path, qtbot, monkeypatch,
):
    app, projects = project
    document, viewer = open_map(app, projects, tmp_path, qtbot)
    card = app.create_card("Старое существо", card_type="creature")
    app.cards_service.update_card_fields(card.id, {"token_cells_h": 2, "creature_size": "tiny"})
    token = app.actions.place_card(document.id, card.id, 150, 150, cells_w=3)
    item = viewer.view._tokens[0]
    summary = item.presentation
    assert (summary.cells_w, summary.cells_h) == (3, 2)
    assert summary.card_size_override and summary.placement_size_override
    assert "ручной размер размещения" in item.toolTip()
    assert "ручной размер базовой карточки" in item.toolTip()

    app.maps._token_action(document.id, token.id, "reset_placement_size")
    summary = item.presentation
    assert (summary.cells_w, summary.cells_h) == (1, 2)
    assert summary.card_size_override and not summary.placement_size_override
    app.maps_service.undo_stack(document.id).undo()
    assert item.presentation.placement_size_override
    app.maps_service.undo_stack(document.id).redo()

    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    app.maps._token_action(document.id, token.id, "reset_card_size")
    assert item.presentation.card_size_override
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    app.maps._token_action(document.id, token.id, "reset_card_size")
    assert (item.presentation.cells_w, item.presentation.cells_h) == (.5, .5)
    assert not item.presentation.card_size_override


@pytest.mark.parametrize("failure", ["backup", "postcheck", None])
def test_card9_verified_transition_preserves_world_and_legacy_sizes(
    project, tmp_path, qtbot, monkeypatch, failure,
):
    app, projects = project
    document, _ = open_map(app, projects, tmp_path, qtbot)
    card = app.create_card("Старый персонаж", card_type="character")
    app.cards_service.update_card_fields(card.id, {"token_cells_h": 2})
    token = app.actions.place_card(document.id, card.id, 150, 150, cells_w=3, dead=True)
    assert projects.save_current()
    store = projects.store
    before = store.load()
    original = store.path.read_bytes()
    updated = replace(before, revision=before.revision + 1, cards=tuple(
        aggregate.with_fields({"creature_size": "gargantuan"})
        if aggregate.id == card.id else aggregate for aggregate in before.cards
    ))
    pattern = "LODANDSY-before-Card9-*.lodbackup"
    if failure == "backup":
        def broken_backup(*args, **kwargs):
            raise ProjectError("Пробное восстановление недоступно")

        monkeypatch.setattr(store, "restore_with_snapshot", broken_backup)
    elif failure == "postcheck":
        write = store._write_delta

        def broken_write(connection, *args):
            write(connection, *args)
            connection.execute("UPDATE card_content SET payload_version=8 WHERE id=?", (card.id,))

        monkeypatch.setattr(store, "_write_delta", broken_write)
    if failure:
        with pytest.raises(ProjectError):
            store.save(updated)
        assert store.load() == before and store.path.read_bytes() == original
        return

    assert store.load() == before and store.path.read_bytes() == original
    store.save(updated)
    assert store.load() == updated
    with closing(connect_database(store.path, readonly=True)) as connection:
        version, content = connection.execute(
            "SELECT payload_version,content FROM card_content WHERE id=?", (card.id,),
        ).fetchone()
        assert version == 9
        assert json.loads(content)["fields"]["creature_size"] == "gargantuan"
        assert connection.execute("SELECT payload_version FROM map_document").fetchone() == (11,)
    backup, = tmp_path.glob(pattern)
    with closing(SQLiteProjectStore.restore(backup, tmp_path / "before-card9")) as restored:
        assert restored.load() == before and restored.project_id == store.project_id
        assert restored.load().maps[0].tokens == (token,)
    path = store.root
    store.close()
    with closing(SQLiteProjectStore.open(path)) as reopened:
        assert reopened.load() == updated
        reopened.save(replace(updated, revision=updated.revision + 1))
        latest = tmp_path / "after-card9.lodbackup"
        reopened.backup(latest)
        with closing(SQLiteProjectStore.restore(latest, tmp_path / "after-card9")) as restored:
            assert restored.load() == reopened.load()
    assert tuple(tmp_path.glob(pattern)) == (backup,)
