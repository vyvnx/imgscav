# logger.py
import sys
import datetime

class _Logger:
    def log(self, msg: str):
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{ts}] {msg}", file=sys.stdout, flush=True)

logger = _Logger()

