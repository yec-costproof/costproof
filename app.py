import json
import os
import queue
import threading
import time
from collections import defaultdict, deque

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import core

HERE = os.path.dirname(os.path.abspath(__file__))
UI_DIR = os.path.join(HERE, "ui")
STATIC_DIR = os.path.join(HERE, "static")
os.makedirs(STATIC_DIR, exist_ok=True)

app = FastAPI(title="CostProof", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/ui", StaticFiles(directory=UI_DIR), name="ui")

# One live proof at a time, so two visitors cannot double the spend. Cached
# replays never reach this gate.
_run_gate = threading.Lock()
_ip_hits: dict[str, deque] = defaultdict(deque)
_ip_lock = threading.Lock()
IP_LIMIT = int(os.environ.get("COSTPROOF_IP_RUNS_PER_HOUR", "8"))
IP_WINDOW = 3600.0

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def _sse_error(message: str) -> StreamingResponse:
    def gen():
        yield "data: " + json.dumps({"type": "error", "message": message}, ensure_ascii=False) + "\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _ip_allowed(ip: str) -> bool:
    now = time.time()
    with _ip_lock:
        hits = _ip_hits[ip]
        while hits and now - hits[0] > IP_WINDOW:
            hits.popleft()
        if len(hits) >= IP_LIMIT:
            return False
        hits.append(now)
        return True


@app.get("/")
def index():
    return FileResponse(os.path.join(UI_DIR, "index.html"))


@app.get("/api/health")
def health():
    usage = core.usage_today()
    return {
        "ok": True,
        "has_key": bool(core._api_key()),
        "live_runs_today": usage["count"],
        "live_runs_left": usage["left"],
        "live_now": _run_gate.locked(),
    }


@app.get("/api/sample")
def sample():
    path = os.path.join(core.DATA_DIR, "sample.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return JSONResponse(json.load(fh))
    return JSONResponse({"error": "no sample yet"}, status_code=404)


@app.get("/api/run/{run_id}")
def get_run(run_id: str):
    runs = core._load_json(core.RUNS_FILE, {})
    if run_id in runs:
        return JSONResponse(runs[run_id])
    return JSONResponse({"error": "not found"}, status_code=404)


@app.get("/api/run")
def run(
    request: Request,
    q: str = Query(..., min_length=2, max_length=300),
    region: str = Query("US", max_length=8),
    vendors: str = Query("", max_length=400),
):
    vendor_list = [v.strip() for v in vendors.split(",") if v.strip()][:3]
    ip = _client_ip(request)

    if not _ip_allowed(ip):
        return _sse_error("Too many live proofs from this connection. Cached comparisons still work — try an example.")

    if not _run_gate.acquire(blocking=False):
        return _sse_error("Another proof is already running. This demo runs one live proof at a time to keep the wallet alive — try again in a minute.")

    events: queue.Queue = queue.Queue()

    def emit(event):
        events.put(event)

    def worker():
        try:
            core.run_pipeline(q, region=region, vendors=vendor_list, emit=emit, force=False)
        except Exception as exc:
            emit({"type": "error", "message": str(exc)})
        finally:
            events.put(None)
            _run_gate.release()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    def stream():
        while True:
            try:
                event = events.get(timeout=20)
            except queue.Empty:
                if not thread.is_alive():
                    break
                yield ": keep-alive\n\n"
                continue
            if event is None:
                break
            yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
            if event.get("type") in ("done", "error"):
                break

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)
