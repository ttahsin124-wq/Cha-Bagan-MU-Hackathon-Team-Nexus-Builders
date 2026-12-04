"""python -m app.worker: drain the outbox every second, in its own process beside the API."""
import os
import time

from app.adapters.remediation.sim_cluster import SimCluster
from app.adapters.store.sqlite import SqliteStore
from app.worker.runner import drain

if __name__ == "__main__":
    store = SqliteStore(os.environ.get("DB_PATH", "data/ops.db"))
    cluster = SimCluster(store)
    print("worker: draining outbox every 1 s (Ctrl+C to stop)")
    while True:
        n = drain(store, cluster)
        if n:
            print(f"worker: executed {n} action(s)")
        time.sleep(1)
