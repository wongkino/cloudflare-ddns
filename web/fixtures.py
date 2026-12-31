BASE = {
    "updated_at": "2026-10-17T21:04:12+08:00",
    "watching": True,
    "failed": False,
    "proxied": False,
    "dry_run": False,
    "interval_seconds": 30,
}


def change(at, name, kind, before, after):
    return {"at": at, "name": name, "type": kind, "before": before, "after": after}


SINGLE = {
    **BASE,
    "types": ["A"],
    "addresses": {"A": "203.0.113.10"},
    "zones": [{"domain": "example.com", "names": ["example.com"]}],
    "history": [
        change("2026-10-17T18:02:41+08:00", "example.com", "A", "203.0.113.8", "203.0.113.10"),
    ],
}

MULTI = {
    **BASE,
    "types": ["A", "AAAA"],
    "addresses": {"A": "203.0.113.10", "AAAA": "2001:db8:1::10"},
    "zones": [
        {"domain": "example.com", "names": ["wan1.example.com"]},
        {"domain": "example.net", "names": ["example.net"]},
    ],
    "history": [
        change("2026-10-17T18:02:41+08:00", "wan1.example.com", "A", "203.0.113.8", "203.0.113.10"),
        change("2026-10-17T18:02:41+08:00", "example.net", "A", "203.0.113.8", "203.0.113.10"),
        change("2026-10-12T07:40:18+08:00", "example.net", "AAAA", None, "2001:db8:1::10"),
    ],
}

SAMPLES = {
    "single": SINGLE,
    "multi": MULTI,
    # 查不到 IPv6，而且最近一輪失敗。
    "failed": {**MULTI, "failed": True, "proxied": True, "addresses": {"A": "203.0.113.10"}},
    # 剛啟動，第一輪還沒結束。
    "waiting": {**MULTI, "updated_at": None, "watching": False, "addresses": {}, "history": []},
}
