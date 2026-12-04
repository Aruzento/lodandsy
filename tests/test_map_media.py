from collections import Counter
from dataclasses import replace

from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor, QImage

from lodandsy.application import media_service
from lodandsy.domain.card import Portrait
from prototypes.map_media_benchmark import make_assets
from tests.test_map_presentation import render
from tests.test_map_tokens_grid import open_map

pytest_plugins = ["tests.project_fixture"]


def place(app, map_id, assets, index, *, player=False):
    card = app.create_card(
        f"Token {index}", card_type="character" if player else "object", player=player,
    )
    app.cards_service.update_card(card.id, portrait=Portrait(assets[index].id))
    return app.actions.place_card(map_id, card.id, 48 + 90 * index, 100)


def test_fifth_image_does_not_invalidate_four_displayed_tokens(
    project, tmp_path, qtbot, monkeypatch,
):
    app, project = project
    app.window.resize(1450, 900)
    app.window.show()
    document, widget = open_map(app, project, tmp_path, qtbot)
    view = widget.view
    app.maps_service.edit_map(document.id, grid=replace(document.grid, enabled=False))
    assets = make_assets(project, tmp_path, 5)
    decodes = Counter()
    decode = media_service.read_card_image

    def counted(path, *args):
        decodes[path.name] += 1
        return decode(path, *args)

    monkeypatch.setattr(media_service, "read_card_image", counted)
    first_four = [place(app, document.id, assets, index) for index in range(4)]
    colors = [QColor.fromHsv(index * 47 % 360, 240, 235).rgba() for index in range(5)]

    def matches(tokens):
        frame = render(view)
        return [
            frame.pixelColor(view.mapFromScene(QPointF(token.x, token.y))).rgba() == color
            for token, color in zip(tokens, colors, strict=False)
        ]

    qtbot.waitUntil(lambda: all(matches(first_four)), timeout=5000)
    assert sum(decodes.values()) == 4
    fifth = place(app, document.id, assets, 4, player=True)
    for _ in range(20):
        qtbot.wait(15)
        assert all(matches(first_four)), "A previously displayed image became a placeholder"
    qtbot.waitUntil(lambda: all(matches([*first_four, fifth])), timeout=5000)
    assert sum(decodes.values()) == 5


def test_canvas_assets_are_shared_and_released_independently_of_card_cache(
    project, tmp_path, qtbot,
):
    app, project = project
    app.window.show()
    document, widget = open_map(app, project, tmp_path, qtbot)
    assets = make_assets(project, tmp_path, 5)
    root = project.store.root
    service = app.maps_service
    layer = service.add_layer(document.id, "Objects")
    raster = service.add_object(document.id, layer.id, assets[0].id, 100, 160)
    first = place(app, document.id, assets, 0)
    second = app.actions.place_card(document.id, first.card_id, 170, 100)
    player = app.maps.open_presentation(document.id)
    pool = app.media.scene_images
    key = (root, assets[0].path, False)
    qtbot.waitUntil(lambda: pool.image(*key) is not None and player.view._display_ready)
    viewer_items = widget.view._image_items[key]
    ids = {item.token.id if hasattr(item, "token") else item.value.id for item in viewer_items}
    assert ids == {first.id, second.id, raster.id}
    assert key in player.view._image_items
    original = pool.image(*key).cacheKey()

    for asset in assets:
        app.media.preview(root, asset.path)
    qtbot.waitUntil(lambda: not app.media._pending, timeout=5000)
    assert len(app.media._cache) == 4  # Five 4 MiB images exceed the unrelated preview LRU.
    assert pool.image(*key).cacheKey() == original

    service.edit_object(document.id, raster.id, x=150, rotation=47)
    service.edit_token(document.id, first.id, x=94, rotation=23)
    qtbot.wait(30)
    assert pool.image(*key).cacheKey() == original

    service.edit_token(document.id, second.id, image_override=assets[1].id, hidden=True)
    hidden = (root, assets[1].path, True)
    qtbot.waitUntil(lambda: pool.image(*hidden) is not None)
    assert all(candidate[:2] != hidden[:2] for candidate in player.view._image_items)
    image = pool.image(*hidden)
    assert image.pixelColor(0, 0).alpha() == 0
    center = image.pixelColor(image.width() // 2, image.height() // 2)
    assert center.red() == center.green() == center.blue() and center.alpha() == 255
    assert pool.image(*key).cacheKey() == original

    app.window_manager.close_window(f"map:{document.id}")
    qtbot.waitUntil(lambda: pool.retained_bytes == 0)
    assert not pool._pending


def test_visible_image_budget_and_obsolete_results(qtbot, tmp_path):
    from lodandsy.application.scene_images import MAX_PENDING, SCENE_IMAGE_BUDGET, SceneImages

    jobs = []
    decodes = []

    def submit(operation, callback):
        jobs.append((operation, callback))

    def decode(root, name, muted, edge):
        decodes.append((root, name, edge))
        value = QImage(edge, edge, QImage.Format.Format_ARGB32_Premultiplied)
        value.fill(0xFF7744DD)
        return value

    def finish_one():
        operation, callback = jobs.pop(0)
        callback(operation(), None)
        assert len(jobs) <= MAX_PENDING

    pool = SceneImages(submit, decode, root=tmp_path)
    visible = {(tmp_path, str(index), False): 1024 for index in range(20)}
    first, *rest = visible
    pool.demand("viewer", {first: 1024})
    qtbot.waitUntil(lambda: len(jobs) == 1)
    finish_one()
    assert pool.image(*first).width() == 1024
    pool.demand("editor", visible)
    qtbot.waitUntil(lambda: len(jobs) == MAX_PENDING)
    assert pool.image(*first).width() == 512
    while jobs:
        finish_one()
    assert len(decodes) == len(set(decodes)) == 20
    assert all(pool.image(*key).width() == 512 for key in visible)
    assert pool.retained_bytes <= SCENE_IMAGE_BUDGET

    pool.demand("editor", {})
    qtbot.waitUntil(lambda: len(jobs) == 1)
    assert pool.image(*first).width() == 512  # Old tier stays visible during an upgrade.
    other = tmp_path / "other"
    current = (other, first[1], False)
    pool.invalidate(other)
    pool.demand("obsolete viewer", visible)
    pool.demand("viewer", {current: 32})
    qtbot.waitUntil(lambda: len(jobs) == 2)
    finish_one()
    assert pool.retained_bytes == 0 and pool.image(*first) is None
    finish_one()
    assert pool.image(*current).width() == 32
    assert all(pool.image(*key) is None for key in rest)
    pool.shutdown()
    assert pool.retained_bytes == 0
