"""用範例資料預覽狀態頁：python3 -m web.dev_server [single|multi|failed|waiting]"""

import os
import sys
import threading

from .fixtures import SAMPLES
from .server import start


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "single"
    if name not in SAMPLES:
        raise SystemExit(f"範例只有：{', '.join(SAMPLES)}")
    port = int(os.environ.get("WEB_PORT", "8765"))
    start(port, lambda: SAMPLES[name])
    print(f"http://127.0.0.1:{port} ({name})", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
