"""Compare migration archives on a disposable workload with separate saves."""

import argparse
import json
import math
import random
import statistics
import tempfile
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from lodandsy.application.sqlite_project_store import ProjectSnapshot, SQLiteProjectStore
from lodandsy.domain.actor_state import ActorState
from lodandsy.domain.card import Card
from lodandsy.domain.map_document import MapDocument, MapText, TokenInstance


def run(root, asset_mib):
    source = root / "attachment.bin"
    source.write_bytes(random.Random(103).randbytes(asset_mib * 1024**2))
    world = root / "World"
    actor = ActorState("Object", (("hp_current", None), ("hp_temp", 0)))
    object_card = Card("Object", card_type="object", actors=(actor,))
    cards = [object_card]
    maps = []
    revision = 0
    timings = {}
    with closing(SQLiteProjectStore.create(world)) as store:
        project_id = store.project_id
        asset = store.import_asset(source)

        def save(phase):
            nonlocal revision
            revision += 1
            started = time.perf_counter()
            store.save(ProjectSnapshot(tuple(cards), revision, (asset,), tuple(maps)))
            elapsed = (time.perf_counter() - started) * 1000
            timings.setdefault(phase, []).append(elapsed)

        save("initial")
        for index in range(20):
            card = Card(f"Creature {index}", card_type="creature").with_fields(
                {"creature_size": "large"}
            )
            cards.append(card)
            save("card_create")
            cards[-1] = card.with_fields({"creature_size": "tiny"})
            save("card_edit")

        for index in range(20):
            maps.append(MapDocument(f"Map {index}", asset.id))
            save("map_create")

        for index, document in enumerate(maps):
            token = TokenInstance(object_card.id, 100, 100, actor_id=actor.id, cells_w=0.5)
            maps[index] = replace(document, tokens=(token,))
            save("map10")

        for index, document in enumerate(maps):
            maps[index] = replace(document, tokens=(replace(document.tokens[0], hidden=True),))
            save("map11")

        for index, document in enumerate(maps):
            maps[index] = replace(document, texts=(MapText("Note", 200, 200),))
            save("map12")
        assert store.load().revision == revision

    with closing(SQLiteProjectStore.open(world)) as reopened:
        assert len(reopened.load().maps) == len(reopened.load().cards) - 1 == 20
    archives = sorted(root.glob("LODANDSY-before-*.lodbackup"))
    for level in ("Card9", "Map10", "Map11", "Map12"):
        sample = next(path for path in archives if f"before-{level}-" in path.name)
        with closing(SQLiteProjectStore.restore(sample, root / f"restore-{level}")) as restored:
            assert 0 < restored.load().revision < revision
            assert restored.project_id == project_id
    measurements = {
        phase: {
            "p50_ms": round(statistics.median(values), 2),
            "p95_ms": round(sorted(values)[math.ceil(len(values) * 0.95) - 1], 2),
            "total_ms": round(sum(values), 2),
        }
        for phase, values in timings.items()
    }
    return {
        "attachment_mib": asset_mib,
        "saves": revision,
        "archives": len(archives),
        "archive_bytes": sum(item.stat().st_size for item in archives),
        "archive_counts": {
            level: sum(f"before-{level}-" in path.name for path in archives)
            for level in ("Card9", "Map10", "Map11", "Map12")
        },
        "save_ms": round(sum(sum(values) for values in timings.values()), 2),
        "phases": measurements,
        "restored_each_boundary": True,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--asset-mib", type=int, default=8, choices=(1, 4, 8))
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="lodandsy-backup-benchmark-") as directory:
        result = run(Path(directory), args.asset_mib)
    output = json.dumps(result, indent=2)
    args.report.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
