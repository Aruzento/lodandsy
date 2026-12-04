"""One bounded set of decoded images for the active map surfaces."""

import math
from collections import deque

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImage

SCENE_IMAGE_BUDGET = 32 * 1024**2
MAX_PENDING = 4
MAX_EDGE = 1024


def image_size_at_edge(size, edge):
    scaled = size.scaled(QSize(edge, edge), Qt.AspectRatioMode.KeepAspectRatio)
    return QSize(max(1, scaled.width()), max(1, scaled.height()))


def scaled_image(image, edge):
    if max(image.width(), image.height()) <= edge:
        return image
    return image.scaled(
        image_size_at_edge(image.size(), edge), Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


class SceneImages(QObject):
    changed = Signal(object)

    def __init__(self, submit, decode, parent=None, *, root=None):
        super().__init__(parent)
        self._submit, self._decode = submit, decode
        self._demands = {}
        self._targets = {}
        self._images = {}
        self._pending = set()
        self._queue = deque()
        self._generation = 0
        self._root = root
        self._closed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._plan)

    @property
    def retained_bytes(self):
        return sum(image.sizeInBytes() for _, image in self._images.values())

    def image(self, root, name, muted=False):
        entry = self._images.get((root, name, muted))
        return entry[1] if entry is not None else None

    def demand(self, owner, requests):
        if self._closed:
            return
        tiers = {
            key: 1 << (math.ceil(max(32, min(MAX_EDGE, pixels))) - 1).bit_length()
            for key, pixels in requests.items()
            if key[0] == self._root
        }
        if tiers == self._demands.get(owner, {}):
            return
        if tiers:
            self._demands[owner] = tiers
        else:
            self._demands.pop(owner, None)
        self._timer.start(0)

    def invalidate(self, root):
        if self._closed:
            return
        self._root = root
        self._generation += 1
        before = tuple(self._images)
        self._images.clear()
        self._targets.clear()
        self._queue.clear()
        for owner, requests in tuple(self._demands.items()):
            self.demand(owner, requests)
        self._timer.start(0)
        for key in before:
            if key[0] == root:
                self.changed.emit(key)

    def shutdown(self):
        self._closed = True
        self._generation += 1
        self._timer.stop()
        self._demands.clear()
        self._targets.clear()
        self._images.clear()
        self._queue.clear()

    def _plan(self):
        targets = {}
        for requests in self._demands.values():
            for key, edge in requests.items():
                targets[key] = max(edge, targets.get(key, 0))
        # A global ceiling reserves space for every currently displayed resource.
        # Reducing the ceiling keeps an existing bitmap available at lower resolution.
        ceiling = MAX_EDGE
        while ceiling > 1 and sum(4 * min(edge, ceiling)**2 for edge in targets.values()) > (
            SCENE_IMAGE_BUDGET
        ):
            ceiling //= 2
        self._targets = {key: min(edge, ceiling) for key, edge in targets.items()}
        for key in self._images.keys() - self._targets.keys():
            del self._images[key]
        for key, (edge, image) in tuple(self._images.items()):
            target = self._targets[key]
            if edge > target:
                self._images[key] = (target, scaled_image(image, target))
                self.changed.emit(key)
        self._queue = deque(self._targets)
        self._pump()

    def _pump(self):
        if self._closed or self._timer.isActive():
            return
        generation = self._generation
        while self._queue and len(self._pending) < MAX_PENDING:
            key = self._queue.popleft()
            edge = self._targets[key]
            loaded = self._images.get(key)
            job = generation, key
            if job in self._pending or (loaded is not None and loaded[0] == edge):
                continue
            self._pending.add(job)
            self._submit(
                lambda key=key, edge=edge: self._decode(*key, edge),
                lambda image, error, job=job, edge=edge: self._complete(job, edge, image, error),
            )

    def _complete(self, job, edge, image, error):
        self._pending.discard(job)
        generation, key = job
        target = self._targets.get(key)
        if generation == self._generation and target is not None:
            previous = self._images.get(key)
            if not error or previous is None:
                result = scaled_image(image, target) if not error else QImage()
            else:
                result = previous[1]
            self._images[key] = (target if error else min(edge, target), result)
            self.changed.emit(key)
            if not error and edge < target:
                self._queue.append(key)
        self._pump()
