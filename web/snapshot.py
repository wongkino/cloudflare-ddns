import json
import os
from datetime import datetime

LIMIT = 100


def path():
    return os.environ.get("WEB_DATA", "/tmp/cloudflare-ddns.json")


def load_history():
    try:
        with open(path(), encoding="utf-8") as handle:
            history = json.load(handle)["history"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return history if isinstance(history, list) else []


def save_history(history):
    temporary = path() + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(temporary)), exist_ok=True)
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"history": history}, handle, ensure_ascii=False)
    os.replace(temporary, path())


class Snapshot:
    """狀態頁的資料。放在記憶體，只有更換紀錄變動時才寫檔。

    每次都換成新的 dict，網頁執行緒讀到的內容一定完整，不需要鎖。
    """

    def __init__(self, zones, types, proxied, dry_run, interval):
        self.data = {
            "updated_at": None,
            "watching": False,
            "failed": False,
            "proxied": proxied,
            "dry_run": dry_run,
            "interval_seconds": interval,
            "types": types,
            "addresses": {},
            "zones": zones,
            "history": load_history(),
        }

    def record(self, found, changes):
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        fresh = [] if self.data["dry_run"] else [{"at": now, **change} for change in changes]
        self.data = {
            **self.data,
            "updated_at": now,
            "watching": True,
            "failed": False,
            "addresses": {kind: address for kind, address in found.items() if address},
            "history": (fresh + self.data["history"])[:LIMIT],
        }
        if fresh:
            save_history(self.data["history"])

    def fail(self):
        self.data = {**self.data, "failed": True}
