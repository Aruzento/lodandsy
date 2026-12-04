from uuid import uuid4

import pytest
from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QAbstractItemView, QApplication

from lodandsy.domain.actor_state import ActorRef
from lodandsy.domain.currency import CUSTOM, RATE_SCALE, CoinAmount, CurrencySystem, Denomination
from lodandsy.ui.card_creation_dialog import CardCreationDialog
from lodandsy.ui.entity_picker import EntityPicker
from tests.test_map_tokens_grid import open_map

pytest_plugins = ["tests.project_fixture"]


def run_dialog(request, configure):
    failures = []

    def interact():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, CardCreationDialog)
            configure(dialog)
        except Exception as error:
            failures.append(error)
            if dialog is not None:
                dialog.reject()

    QTimer.singleShot(0, interact)
    request()
    if failures:
        raise failures[0]


def fill(dialog, title, kind, *, player=False, denomination=None, **fields):
    dialog.title_edit.setText(title)
    dialog.card_type.setCurrentIndex(dialog.card_type.findData(kind))
    dialog.player.setChecked(player)
    if denomination is not None:
        dialog.denomination.setCurrentIndex(dialog.denomination.findData(denomination))
    for key, raw in fields.items():
        dialog.initial_fields[key].setText(raw)


@pytest.mark.parametrize("player", [False, True])
def test_dropping_existing_card_preserves_both_tree_scrollbars(
    project, tmp_path, qtbot, player,
):
    app, projects = project
    app.window.show()
    document, viewer = open_map(app, projects, tmp_path, qtbot)
    with app.core.transaction():
        opened = app.create_card("Expanded folder", card_type="folder")
        for number in range(60):
            app.create_card(f"Child {number}", opened.id)
        card = app.create_card("Participant", opened.id, card_type="character", player=player)
        for number in range(12):
            app.create_card(f"After {number}", opened.id)
    panel = app.window.tree_panel
    tree = panel.tree_view
    tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    tree.header().setStretchLastSection(False)
    tree.setColumnWidth(0, 900)
    tree.expand(panel.tree_model.index_for_node(f"card:{opened.id}"))
    key = f"card:{card.id}"
    index = panel.tree_model.index_for_node(key)
    tree.setCurrentIndex(index)
    tree.scrollTo(index)
    qtbot.waitUntil(lambda: tree.verticalScrollBar().value() > 0)
    horizontal = tree.horizontalScrollBar()
    horizontal.setValue(110)
    before = tree.verticalScrollBar().value(), horizontal.value()
    assert before[0] > 0 and before[1] > 0
    expanded = panel.expanded_keys()
    resets = []
    panel.tree_model.modelReset.connect(lambda: resets.append(True))
    mime = panel.tree_model.mimeData([index])
    where = viewer.view.mapFromScene(140, 135)
    drop = QDropEvent(
        QPointF(where), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    viewer.view.dropEvent(drop)
    assert drop.isAccepted()
    qtbot.wait(30)  # QTreeView applies pending item layout after the drop returns.
    assert (tree.verticalScrollBar().value(), horizontal.value()) == before
    assert panel.current_node_key() == key and app.core.selected_id == card.id
    assert panel.expanded_keys() == expanded
    assert not resets
    token, = app.maps_service.get_map(document.id).tokens
    assert viewer.view.selected_token_id() == token.id
    assert app.cards.get(card.id).actor(token.actor_id).inventory_id is not None
    assert not app.card_views.opened_ids


@pytest.mark.parametrize("parent_kind", [None, "folder", "note", "nested"])
def test_explicit_creation_reveals_exact_uuid_and_opens_one_editor(
    project, qtbot, parent_kind,
):
    app, _ = project
    app.window.show()
    with app.core.transaction():
        untouched = app.create_card("Already expanded", card_type="folder")
        app.create_card("Repeated title", untouched.id)
        for number in range(55):
            app.create_card(f"Earlier {number}")
        if parent_kind == "nested":
            first = app.create_card("Outer folder", card_type="folder")
            second = app.create_card("Card parent", first.id)
            parent = app.create_card("Inner folder", second.id, card_type="folder")
            ancestors = (first, second, parent)
        elif parent_kind is not None:
            parent = app.create_card("Closed branch", card_type=parent_kind)
            ancestors = (parent,)
        else:
            parent, ancestors = None, ()
    panel = app.window.tree_panel
    tree = panel.tree_view
    tree.expand(panel.tree_model.index_for_node(f"card:{untouched.id}"))
    assert tree.isExpanded(panel.tree_model.index_for_node(f"card:{untouched.id}"))
    for ancestor in ancestors:
        assert not tree.isExpanded(panel.tree_model.index_for_node(f"card:{ancestor.id}"))
    known_ids = {card.id for card in app.cards.all()}

    def choose(dialog):
        fill(dialog, "Repeated title", "note")
        dialog.accept()

    if parent is None:
        run_dialog(panel.request_create_root, choose)
    else:
        index = panel.tree_model.index_for_node(f"card:{parent.id}")
        run_dialog(lambda: panel.request_create_child(index), choose)
    card, = [card for card in app.cards.all() if card.id not in known_ids]
    key = f"card:{card.id}"
    assert card.parent_id == (parent.id if parent else None)
    assert panel.current_node_key() == key == app.navigator_selection
    for ancestor in (*ancestors, untouched):
        assert tree.isExpanded(panel.tree_model.index_for_node(f"card:{ancestor.id}"))
    index = panel.tree_model.index_for_node(key)
    qtbot.waitUntil(lambda: tree.viewport().rect().intersects(tree.visualRect(index)))
    assert tree.verticalScrollBar().value() > 0
    window = app.window_manager.find_window(f"card-editor:{card.id}")
    assert window is not None
    assert app.open_card_editor(card.id) is window
    assert app.card_views.opened_ids == (card.id,)


def test_new_item_persists_weight_and_price_with_custom_denomination(project, tmp_path):
    app, projects = project
    path = tmp_path / "Currency world"
    assert projects.create_project(path)
    base = Denomination(str(uuid4()), "Луна", "л", RATE_SCALE)
    small = Denomination(str(uuid4()), "Искра", "и", 1)
    currency = CurrencySystem(CUSTOM, base.id, (base, small))
    app.economy.apply_settings(app.economy.settings, currency, ())

    def choose(dialog):
        fill(dialog, "Компас", "item", denomination=small.id, weight="2.75", cost="15")
        assert dialog.denomination.currentData() == small.id
        dialog.accept()

    run_dialog(app.window.tree_panel.request_create_root, choose)
    item, = app.cards.all()
    assert item.value("weight") == 2.75
    assert item.value("cost") == CoinAmount(small.id, 15)
    assert app.card_views.opened_ids == (item.id,)
    assert projects.save_current()
    assert projects.create_project(tmp_path / "Other", preserve_current=False)
    projects.open_project(path)
    assert app.cards.get(item.id) == item and app.economy.currency == currency


@pytest.mark.parametrize("kind", ["character", "creature"])
@pytest.mark.parametrize("zero", [False, True])
def test_initial_stats_set_only_manual_modes_and_initialize_player_hp(project, kind, zero):
    app, _ = project
    hits, armor, speed = (0, 0, 0) if zero else (21, 14.5, 37.5)

    def choose(dialog):
        fill(dialog, "Участник", kind, player=True, hp_max=str(hits), ac=str(armor),
             speed=str(speed))
        dialog.accept()

    run_dialog(app.window.tree_panel.request_create_root, choose)
    card, = app.cards.all()
    values = dict(card.values)
    assert {key: values[key] for key in ("hp_max", "ac", "speed")} == {
        "hp_max": hits, "ac": armor, "speed": speed,
    }
    assert all(values[key + "_mode"] == "manual" for key in ("hp_max", "ac", "speed"))
    actor, = card.actors
    assert actor.id == card.default_actor_id and actor.value("hp_current") == hits
    assert app.actions.inventory_owner(actor.inventory_id) == ActorRef(card.id, actor.id)
    assert app.window.tree_panel.current_node_key() == f"card:{card.id}"
    assert app.card_views.opened_ids == (card.id,)


def test_empty_zero_and_hidden_fields_use_existing_defaults(project):
    app, _ = project
    panel = app.window.tree_panel

    def choose_empty(dialog):
        fill(dialog, "Карта", "item")
        dialog.accept()

    def choose_zero(dialog):
        fill(dialog, "Кольцо", "item", weight="0", cost="0")
        dialog.accept()

    def switch_type(dialog):
        fill(dialog, "Авто", "item", weight="-10", cost="1000000001")
        fill(dialog, "Авто", "creature", speed="20")
        assert dialog.initial_fields["cost"].isHidden() and dialog.denomination.isHidden()
        dialog.accept()

    for choice in (choose_empty, choose_zero, switch_type):
        run_dialog(panel.request_create_root, choice)
    empty, zero, auto = app.cards.all()
    assert empty.value("weight") is None and empty.value("cost") is None
    assert zero.value("weight") == 0 and zero.value("cost") == CoinAmount(
        app.economy.currency.base_id, 0,
    )
    assert dict(auto.values) == {"speed": 20.0, "speed_mode": "manual"}
    assert auto.value("ac_mode") == "auto"


@pytest.mark.parametrize(
    "kind,field,raw",
    [("creature", "hp_max", "2.5"), ("item", "cost", "-1"), ("item", "weight", "NaN")],
)
def test_invalid_input_and_cancel_leave_no_entities(project, kind, field, raw):
    app, _ = project
    previous_revision = app.core.serial

    def choose(dialog):
        fill(dialog, "Некорректная", kind, player=kind == "creature", **{field: raw})
        dialog.accept()
        assert dialog.isVisible() and dialog.creation is None
        assert dialog.notice.isVisible()
        dialog.reject()

    run_dialog(app.window.tree_panel.request_create_root, choose)
    assert app.core.entities.summaries() == () and app.core.serial == previous_revision
    assert not app.card_views.opened_ids


def test_creation_rolls_back_card_and_inventory_on_late_actor_failure(project, monkeypatch):
    app, _ = project
    create_inventory = app.cards_service.create_inventory

    def fail_after_inventory(*args):
        create_inventory(*args)
        raise ValueError("Inventory setup failed")

    monkeypatch.setattr(app.cards_service, "create_inventory", fail_after_inventory)
    serial = app.core.serial
    with pytest.raises(ValueError, match="Inventory setup failed"):
        app.create_card(
            "Participant", card_type="character", player=True, initial_fields={"hp_max": 15},
        )
    assert app.core.entities.summaries() == () and app.core.serial == serial
    assert not app.card_views.opened_ids


def test_creation_from_map_selects_token_then_opens_new_editor(
    project, tmp_path, qtbot, monkeypatch,
):
    app, projects = project
    document, viewer = open_map(app, projects, tmp_path, qtbot)
    monkeypatch.setattr(EntityPicker, "exec", lambda self: EntityPicker.CREATE)

    def choose(dialog):
        fill(dialog, "Страж", "character", player=True, hp_max="18", ac="13", speed="27")
        dialog.accept()

    original = app.maps_service.get_map(document.id)
    run_dialog(
        lambda: app.maps._add_token(document.id, 125, 140), lambda dialog: dialog.reject(),
    )
    assert app.maps_service.get_map(document.id) == original and not app.cards.all()
    run_dialog(lambda: app.maps._add_token(document.id, 125, 140), choose)
    card, = app.cards.all()
    token, = app.maps_service.get_map(document.id).tokens
    assert token.card_id == card.id and token.actor_id == card.default_actor_id
    assert viewer.view.selected_token_id() == token.id
    assert dict(card.values)["speed_mode"] == "manual"
    assert card.actor(token.actor_id).value("hp_current") == 18
    assert app.card_views.opened_ids == (card.id,)
    assert app.window.tree_panel.current_node_key() == f"card:{card.id}"
    assert projects.save_current()
    assert projects.store.load().maps[0].tokens == (token,)
    assert projects.store.load().cards == (card,)
    path = projects.store.root
    assert projects.create_project(tmp_path / "Other", preserve_current=False)
    projects.open_project(path)
    assert app.cards.get(card.id) == card
    assert app.maps_service.get_map(document.id).tokens == (token,)
