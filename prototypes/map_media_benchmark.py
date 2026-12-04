"""Measure steady-state map image churn on a disposable Windows project."""

import argparse
import ctypes
import json
import math
import tempfile
import time
from collections import Counter, OrderedDict, defaultdict
from contextlib import ExitStack
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from lodandsy.application import media_service
from lodandsy.application.app_controller import AppController
from lodandsy.application.project_controller import ProjectController
from lodandsy.domain.card import Portrait
from lodandsy.ui.app_shell import AppShell


def make_assets(project, folder, count):
    assets = []
    for index in range(count):
        width, height = (1024, 1024) if index < 5 or index % 2 else (384, 768)
        image = QImage(width, height, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        color = QColor.fromHsv(index * 47 % 360, 240, 235)
        painter.fillRect(width // 12, height // 12, width * 5 // 6, height * 5 // 6, color)
        painter.end()
        source = folder / f"asset-{index}.png"
        assert image.save(str(source))
        assets.append(project.store.import_asset(source, known_assets=tuple(assets)))
    project.assets.update((a.id, a) for a in assets)
    return assets


class PaintCounter(QObject):
    def __init__(self):
        super().__init__()
        self.frames = 0

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint:
            self.frames += 1
        return False


def working_set():
    class ProcessMemory(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t) for name in (
                "peak", "working", "paged_peak", "paged", "nonpaged_peak", "nonpaged",
                "pagefile", "pagefile_peak",
            )
        ]

    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    memory = ProcessMemory()
    memory.cb = ctypes.sizeof(memory)
    assert ctypes.windll.psapi.GetProcessMemoryInfo(
        ctypes.c_void_p(kernel.GetCurrentProcess()), ctypes.byref(memory), memory.cb,
    )
    return memory.working


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, choices=(5, 12, 20), required=True)
    parser.add_argument("--views", action="store_true")
    parser.add_argument("--float-editor", action="store_true")
    parser.add_argument("--seconds", type=float, default=2)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    app = QApplication([])
    window = AppShell()
    window.resize(1450, 900)
    window.show()
    controller = AppController(window)
    project = ProjectController(controller)
    media = controller.media
    pool = getattr(media, "scene_images", None)
    counters, decodes = Counter(), Counter()
    paints = PaintCounter()
    decode = media_service.read_card_image

    def read(path, *args, **kwargs):
        decodes[Path(path).name] += 1
        return decode(path, *args, **kwargs)

    class CacheProbe(OrderedDict):
        def popitem(self, *args, **kwargs):
            counters["lru_evictions"] += 1
            return super().popitem(*args, **kwargs)

    def observe(provider):
        def request(*args):
            result = provider(*args)
            counters["paint_pending" if result is None else
                     "paint_missing" if result.isNull() else "paint_hits"] += 1
            if len(args) > 1:
                samples[args[1]].add(result is not None and not result.isNull())
            return result
        return request

    media_service.read_card_image = read
    media._cache = CacheProbe()
    media.ready.connect(lambda *_: counters.update(("media_ready",)))
    samples = defaultdict(set)
    if pool is None:
        media.cached_preview = observe(media.cached_preview)
    else:
        pool.image = observe(pool.image)
        pool.changed.connect(lambda *_: counters.update(("scene_ready",)))

    def pump(seconds):
        start = time.perf_counter()
        rss, pending, gaps = [], [], []
        while time.perf_counter() - start < seconds:
            begin = time.perf_counter()
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            gaps.append((time.perf_counter() - begin) * 1000)
            rss.append(working_set())
            pending.append(len(media._pending) + (len(pool._pending) if pool else 0))
            time.sleep(0.005)
        return {
            "rss_peak_mib": round(max(rss) / 1024**2, 1),
            "pending_peak": max(pending), "pending_last": pending[-1],
            "event_p95_ms": round(sorted(gaps)[math.ceil(len(gaps) * 0.95) - 1], 3),
        }

    def measure(seconds):
        counters.clear()
        decodes.clear()
        samples.clear()
        paints.frames = 0
        result = pump(seconds)
        result.update(counters)
        result.update(
            frames=paints.frames, decodes=sum(decodes.values()),
            repeated_decodes=sum(max(0, n - 1) for n in decodes.values()),
            alternating_assets=sum(len(states) > 1 for states in samples.values()),
            lru_mib=round(sum(i.sizeInBytes() for i in media._cache.values()) / 1024**2, 2),
        )
        if pool is not None:
            result["scene_mib"] = round(pool.retained_bytes / 1024**2, 2)
        return result

    try:
        with ExitStack() as cleanup:
            temporary = cleanup.enter_context(tempfile.TemporaryDirectory(
                prefix="lodandsy-map-media-",
            ))
            folder = Path(temporary)
            project.create_project(folder / "world")
            cleanup.callback(project.store.close)
            cleanup.callback(project.saver.shutdown)
            cleanup.callback(controller.shutdown_features)
            background = QImage(500, 400, QImage.Format.Format_RGB32)
            background.fill(Qt.GlobalColor.darkCyan)
            source = folder / "map.png"
            assert background.save(str(source))
            controller.maps.import_map(source, "Map Media")
            controller.maps.wait_import()
            key = next(iter(controller.maps_service.maps))
            viewer = controller.maps.open_map(key).widget()
            deadline = time.monotonic() + 30
            while viewer.view._background is None and time.monotonic() < deadline:
                pump(0.02)
            assert viewer.view._background is not None
            viewer.view.viewport().installEventFilter(paints)
            assets = make_assets(project, folder, args.count)

            def place(index, *, player=False):
                card = controller.create_card(
                    f"Token {index}", card_type="character" if player else "object", player=player,
                )
                controller.cards_service.update_card(card.id, portrait=Portrait(assets[index].id))
                token = controller.actions.place_card(
                    key, card.id, 48 + 90 * (index % 5), 46 + 90 * (index // 5),
                )
                return card, token

            for index in range(4):
                place(index)
            pump(1)
            warm = measure(0.25)
            for index in range(4, args.count):
                card, token = place(index, player=index == 4)
                if index == 4:
                    first_player = card, token
            pump(1)
            added = measure(args.seconds)
            report = dict(assets=args.count, warm=warm, after_new_player=added)
            if args.views:
                presentation = controller.maps.open_presentation(key)
                editor_window = controller.maps.open_map_editor(key)
                editor = editor_window.widget()
                if args.float_editor:
                    controller.window_manager.focus_window(editor_window.key, floating=True)
                    editor_window.dock.toggleView(True)
                editor.view.viewport().installEventFilter(paints)
                presentation.view.viewport().installEventFilter(paints)
                controller.open_card_editor(first_player[0].id)
                controller.maps.open_map(key)
                if args.float_editor:
                    editor_window.dock.window().show()
                controller.maps._show_portrait(key, first_player[1])
                pump(1)
                if args.float_editor:
                    assert (editor.view.isVisible(), viewer.view.isVisible()) == (True, True)
                    assert presentation.view.isVisible() and controller.maps._portrait_views
                report["with_editor_player_card_portrait"] = measure(args.seconds)
                controller.maps._close_portrait()
                controller.maps.close_presentation(key)
                assert controller.window_manager.close_window(f"map-editor:{key}")
                controller.window_manager.close_window(controller.card_editor_window_key(
                    first_player[0].id,
                ))
                pump(1)
                report["after_close_auxiliary_views"] = measure(args.seconds)
            assert controller.window_manager.close_window(f"map:{key}")
            pump(0.25)
            report["after_close_map"] = measure(0.25)
            args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(json.dumps(report))
            assert project.save_current()
    finally:
        media_service.read_card_image = decode


if __name__ == "__main__":
    main()
