"""Load every scenario-*.compact.json in a folder into the store. Safe to run twice.

Usage: python -m tools.replay [fixtures_dir] [db_path]
Default folder: fixtures/ if the official files are there, else fixtures/synthetic (generated if missing).
"""
import sys
from pathlib import Path

from app.adapters.telemetry.fixture import load_fixture
from app.adapters.store.sqlite import SqliteStore
from tools.make_fixtures import main as make_fixtures


def seed(folder: str | None = None, db_path: str = "data/ops.db") -> list[str]:
    if folder is None:
        folder = "fixtures" if list(Path("fixtures").glob("scenario-*.compact.json")) else "fixtures/synthetic"
    files = sorted(Path(folder).glob("scenario-*.compact.json"))
    if not files and folder == "fixtures/synthetic":
        make_fixtures(folder)
        files = sorted(Path(folder).glob("scenario-*.compact.json"))
    store = SqliteStore(db_path)
    out = []
    for f in files:
        added = store.ingest(load_fixture(f))
        out.append(f"{f.name}: {added} new records")
    return out


if __name__ == "__main__":
    print("\n".join(seed(*sys.argv[1:])))
