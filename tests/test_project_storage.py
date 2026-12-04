import zipfile
from contextlib import closing
from dataclasses import replace

import pytest
from PySide6.QtWidgets import QMessageBox

from lodandsy.application.sqlite_project_store import (
    ProjectError,
    ProjectSnapshot,
    SQLiteProjectStore,
    connect_database,
)
from lodandsy.domain.card import Card
from lodandsy.domain.map_document import MapDocument, MapText

pytest_plugins = ["tests.project_fixture"]


def new_card(title):
    return Card(title, card_type="creature").with_fields({"creature_size": "large"})


def archives(root):
    return set(root.glob("LODANDSY-before-*.lodbackup"))


def test_format_boundaries_survive_reopening_and_deleting_latest_aggregates(tmp_path):
    folder = tmp_path / "world"
    path = tmp_path / "asset.bin"
    path.write_bytes(b"map asset")
    legacy = Card("Legacy", card_type="character")
    with closing(SQLiteProjectStore.create(folder)) as store:
        asset = store.import_asset(path)
        document = MapDocument("Map", asset.id)
        starting = ProjectSnapshot((legacy,), 1, (asset,), (document,))
        store.save(starting)
        text = MapText("Label", 100, 100)
        upgraded = replace(
            starting, cards=(legacy, new_card("New")), revision=2, entities=(),
            maps=(replace(document, texts=(text,)),),
        )
        store.save(upgraded)
        backup, = archives(tmp_path)
        assert backup.name.startswith("LODANDSY-before-Card9-Map12-")
        with closing(SQLiteProjectStore.restore(backup, tmp_path / "restored")) as restored:
            assert restored.load() == starting and restored.project_id == store.project_id
        store.save(replace(starting, revision=3, maps=(), entities=()))
    with closing(SQLiteProjectStore.open(folder)) as store:
        base = store.load()
        newest = legacy.with_fields({"creature_size": "tiny"})
        store.save(replace(
            base, cards=(newest, new_card("Another")), revision=4, entities=(),
            maps=(replace(document, texts=(text,)),),
        ))
        assert archives(tmp_path) == {backup}
        assert store.load().revision == 4


def test_preexisting_card9_seeds_completed_format_without_new_archive(tmp_path):
    with closing(SQLiteProjectStore.create(tmp_path / "world")) as store:
        initial = ProjectSnapshot((new_card("Existing"),), 1)
        store.save(initial)
        with closing(connect_database(store.path)) as connection, connection:
            connection.execute("DROP TABLE project_payload_formats")
        path, root = store.path, store.root
    before = path.read_bytes()
    with closing(SQLiteProjectStore.open(root)) as reopened:
        assert reopened.load() == initial and path.read_bytes() == before
        reopened.save(ProjectSnapshot((), 2))
    with closing(SQLiteProjectStore.open(root)) as reopened:
        reopened.save(ProjectSnapshot((new_card("Later"),), 3))
    assert not archives(tmp_path)


@pytest.mark.parametrize("change", ["unchanged", "changed-attachment", "damaged-archive"])
def test_migration_retry_checks_archived_revision_and_files_after_restart(
    tmp_path, monkeypatch, change,
):
    root = tmp_path / "world"
    with closing(SQLiteProjectStore.create(root)) as store:
        original = ProjectSnapshot((Card("Old"),), 1)
        updated = ProjectSnapshot((*original.cards, new_card("New")), 2)
        attachment = root / "assets" / "note.txt"
        attachment.write_bytes(b"first")
        store.save(original)
        before = store.path.read_bytes()
        write = store._write_delta

        def fail(connection, *args):
            write(connection, *args)
            raise OSError("fault before commit")

        with monkeypatch.context() as fault:
            fault.setattr(store, "_write_delta", fail)
            with pytest.raises(OSError, match="fault before commit"):
                store.save(updated)
        assert store.path.read_bytes() == before
        first, = archives(tmp_path)
        if change == "changed-attachment":
            attachment.write_bytes(b"other")
        if change == "damaged-archive":
            with zipfile.ZipFile(first, "a") as bundle:
                bundle.writestr("foreign.txt", "unsafe")
    with closing(SQLiteProjectStore.open(root)) as store:
        store.save(updated)
        assert store.load() == updated
        copies = archives(tmp_path)
        if change == "unchanged":
            assert copies == {first}
        else:
            next_archive, = copies - {first}
            target = tmp_path / "restored"
            with closing(SQLiteProjectStore.restore(next_archive, target)) as restored:
                assert restored.load() == original
                assert (target / "assets" / "note.txt").read_bytes() == attachment.read_bytes()


def seed_backup(store):
    store.save(ProjectSnapshot((Card("Old"),), 1))
    store.save(ProjectSnapshot((new_card("New"),), 2))


def test_storage_page_lists_owned_copies_and_deletes_only_confirmed_selection(
    project, tmp_path, qtbot, monkeypatch,
):
    app, projects = project
    projects.create_project(tmp_path / "world")
    store = projects.store
    seed_backup(store)
    automatic, = archives(tmp_path)
    legacy = tmp_path / "LODANDSY-before-Map11-000000000001.lodbackup"
    store.backup(legacy, marker=b"")
    manual = tmp_path / "LODANDSY-before-Card9-000000000002.lodbackup"
    store.backup(manual)
    foreign_root = tmp_path / "another"
    with closing(SQLiteProjectStore.create(foreign_root)) as another:
        seed_backup(another)
        foreign, = archives(tmp_path) - {automatic, legacy, manual}
    cache = store.root / ".lodandsy-cache" / "maps-v1" / "sample"
    cache.mkdir(parents=True)
    (cache / "tile.png").write_bytes(b"x" * 1234)
    asset = store.root / "assets" / "original.png"
    asset.write_bytes(b"y" * 321)
    (store.root / "assets" / "notes.txt").write_bytes(b"z" * 171)
    usage = store.storage_usage(store.project_id, lambda: False)
    assert usage.originals == 321 and usage.map_cache == 1234
    assert usage.database == store.path.stat().st_size
    assert usage.world >= usage.database + 321 + 1234 + 171
    assert {entry.path for entry in usage.backups} == {automatic, legacy}
    assert all(entry.project_id == store.project_id for entry in usage.backups)

    app.window.show()
    page = app.open_settings("backup").storage
    qtbot.waitUntil(lambda: page.archives.topLevelItemCount() == 2, timeout=10000)
    rows = [page.archives.topLevelItem(index) for index in range(2)]
    legacy_row = next(row for row in rows if str(legacy) == row.toolTip(0))
    legacy_row.setSelected(True)
    assert page.delete_button.isEnabled() and page.values["backups"].text().startswith("2 ·")

    choices = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))
    notices = []

    def confirmation(dialog):
        notices.append(dialog.informativeText())
        assert dialog.detailedText() == str(legacy)
        return next(choices)

    monkeypatch.setattr(QMessageBox, "exec", confirmation)
    page.delete_button.click()
    assert legacy.exists()
    page.delete_button.click()
    qtbot.waitUntil(lambda: page.archives.topLevelItemCount() == 1, timeout=10000)
    assert all("Старые архивы" in note for note in notices)
    assert not legacy.exists() and automatic.exists() and manual.exists() and foreign.exists()
    app.settings_window.close()


def test_selection_rechecks_identity_and_refuses_manual_replacement(tmp_path):
    with closing(SQLiteProjectStore.create(tmp_path / "world")) as store:
        seed_backup(store)
        entry, = store.storage_usage(store.project_id, lambda: False).backups
        store.backup(entry.path)  # Deliberately use the same filename for a manual backup.
        with pytest.raises(ProjectError, match="Архив изменился"):
            store.delete_automatic_backups((entry,))
        assert entry.path.is_file()
        assert not store.storage_usage(store.project_id, lambda: False).backups
