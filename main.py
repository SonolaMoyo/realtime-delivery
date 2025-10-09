import os
import asyncio
import logging
import random
import sqlite3
from collections import deque
from datetime import datetime, timezone
from typing import Deque, Dict, List, Optional, Set, Tuple

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from typing import List

# ---------------------------
# Configuration
# ---------------------------
USE_SQLITE: bool = True
SQLITE_PATH: str = "readings.db"
BROADCAST_INTERVAL_SECONDS: float = 1.0
MEMORY_WINDOW: int = 500
DEFAULT_SNAPSHOT_WINDOW = 120
WS_ROUTE: str = "/ws"

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("fastapi-realtime-dashboard")

ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    # add your production origin(s) here
]

# ---------------------------
# Models
# ---------------------------

class Reading(BaseModel):
    timestamp: str  # ISO 8601 string
    temperature: float  # °C
    humidity: float     # %


# ---------------------------
# Data / Persistence helpers
# ---------------------------

_memory_buffer: Deque[Reading] = deque(maxlen=MEMORY_WINDOW)

def _db_init() -> None:
    """Create the SQLite table if not exists."""
    con = sqlite3.connect(SQLITE_PATH)
    try:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                temperature REAL NOT NULL,
                humidity REAL NOT NULL
            );
            """
        )
        con.commit()
    finally:
        con.close()

def _db_insert_reading(r: Reading) -> None:
    con = sqlite3.connect(SQLITE_PATH)
    try:
        con.execute(
            "INSERT INTO readings (ts, temperature, humidity) VALUES (?, ?, ?)",
            (r.timestamp, r.temperature, r.humidity),
        )
        con.commit()
    finally:
        con.close()

def _db_fetch_last(limit: int) -> List[Reading]:
    con = sqlite3.connect(SQLITE_PATH)
    try:
        cur = con.execute(
            "SELECT ts, temperature, humidity FROM readings ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = cur.fetchall()
    finally:
        con.close()
    # rows are newest-first; reverse so oldest-first
    rows.reverse()
    return [Reading(timestamp=ts, temperature=temp, humidity=hum) for (ts, temp, hum) in rows]


def _gen_reading() -> Reading:
    """Simulate a sensor reading."""
    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    # Simple ranges; tweak as desired
    temp = round(random.uniform(18.0, 26.0), 1)
    hum = round(random.uniform(30.0, 65.0), 1)
    return Reading(timestamp=now_iso, temperature=temp, humidity=hum)


# ---------------------------
# WebSocket connection manager
# ---------------------------

class ConnectionManager:
    def __init__(self) -> None:
        self._connections: Set[WebSocket] = set()
        self._producer_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    @property
    def count(self) -> int:
        return len(self._connections)

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._connections.add(ws)
            log.info("Client connected. Active=%d", self.count)
            # Start producer if not running
            if not self._producer_task or self._producer_task.done():
                self._producer_task = asyncio.create_task(self._producer_loop())

    def disconnect(self, ws: WebSocket) -> None:
        self._connections.discard(ws)
        log.info("Client disconnected. Active=%d", self.count)
        # If nobody is connected, the producer loop will exit on next iteration.

    async def broadcast_json(self, payload: Dict) -> None:
        """Send JSON payload to all active connections; prune dead ones."""
        if not self._connections:
            return
        send_tasks = []
        for ws in list(self._connections):
            send_tasks.append(self._safe_send(ws, payload))
        if send_tasks:
            await asyncio.gather(*send_tasks, return_exceptions=True)

    async def _safe_send(self, ws: WebSocket, payload: Dict) -> None:
        try:
            await ws.send_json(payload)
        except Exception as e:
            log.warning("Send failed; closing socket. Error=%s", e)
            await self.close(ws, code=1011, reason="send failure")  # 1011 = internal error

    async def _producer_loop(self) -> None:
        """Generate readings and broadcast while at least one client is connected."""
        log.info("Producer loop started.")

        try:
            while self.count > 0:
                reading = _gen_reading()

                # Keep in memory
                _memory_buffer.append(reading)

                # Optional persistence (run sync IO off-thread)
                if USE_SQLITE:
                    await asyncio.to_thread(_db_insert_reading, reading)

                # Broadcast to all clients
                # ⬇️ send typed update
                await self.broadcast_json({"type": "update", "data": reading.dict()})

                await asyncio.sleep(BROADCAST_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            log.info("Producer loop cancelled.")
            raise
        except Exception:
            log.exception("Producer loop error.")
        finally:
            log.info("Producer loop stopped.")

    async def close(self, ws: WebSocket, code: int = 1000, reason: str = "normal closure") -> None:
        """Gracefully close a single socket and remove it."""
        try:
            await ws.close(code=code, reason=reason)
        except Exception:
            # Swallow close errors; we still remove the socket
            pass
        finally:
            self.disconnect(ws)

    async def close_all(self, code: int = 1001, reason: str = "server shutdown") -> None:
        """Gracefully close all sockets (e.g., on shutdown)."""
        conns = list(self._connections)
        if not conns:
            return
        tasks = [self.close(ws, code=code, reason=reason) for ws in conns]
        await asyncio.gather(*tasks, return_exceptions=True)            

manager = ConnectionManager()

# ---------------------------
# FastAPI app
# ---------------------------

app = FastAPI(title="FastAPI WebSocket Live Data Dashboard", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

async def _get_snapshot(window: int) -> List[Reading]:
    if USE_SQLITE:
        return await asyncio.to_thread(_db_fetch_last, window)  # oldest → newest
    else:
        data = list(_memory_buffer)
        if window and len(data) > window:
            data = data[-window:]
        return data  # already oldest → newest

@app.on_event("startup")
async def on_startup() -> None:
    if USE_SQLITE:
        await asyncio.to_thread(_db_init)
        log.info("SQLite enabled at %s", SQLITE_PATH)
    else:
        log.info("SQLite disabled; using in-memory window only.")
    log.info("Startup complete. Broadcast interval=%ss", BROADCAST_INTERVAL_SECONDS)

@app.on_event("shutdown")
async def on_shutdown() -> None:
    log.info("Shutting down; closing %d WebSocket(s)...", manager.count)
    await manager.close_all(code=1001, reason="server shutdown")  # 1001 = going away

@app.get("/health")
async def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/history", response_model=List[Reading])
async def history(limit: int = Query(200, ge=1, le=2000)) -> List[Reading]:
    """
    Return the last `limit` readings.
    - If SQLite is enabled, fetch from DB (oldest→newest).
    - Otherwise, return from in-memory buffer (oldest→newest).
    """
    if USE_SQLITE:
        return await asyncio.to_thread(_db_fetch_last, limit)
    else:
        data = list(_memory_buffer)
        if len(data) > limit:
            data = data[-limit:]
        return data


@app.websocket(WS_ROUTE)
async def websocket_endpoint(ws: WebSocket) -> None:
    """
    WebSocket endpoint that just keeps the connection open to receive broadcasts.
    We also listen for incoming messages to detect client disconnects.
    """
    await manager.connect(ws)

    try:
        # ---- push snapshot once ----
        try:
            snapshot = await _get_snapshot(DEFAULT_SNAPSHOT_WINDOW)
            await ws.send_json({
                "type": "snapshot",
                "data": [r.dict() for r in snapshot]
            })
            
            log.info("Sent snapshot (n=%d) to client", len(snapshot))
        except Exception as e:
            log.warning("Failed to send snapshot: %s", e)
            await manager.close(ws, code=1011, reason="snapshot error")
            return

        # ---- Existing loop to detect disconnects ----
        while True:
            # We don't expect messages from the client, but reading helps detect disconnects.
            await ws.receive_text()
    except WebSocketDisconnect:
        # Client closed connection
        manager.disconnect(ws)
    except Exception:
        # Any other error
        manager.disconnect(ws)
        log.exception("WebSocket error")
        
        # Close with 1011 (internal error) so client knows it wasn't a normal close
        await manager.close(ws, code=1011, reason="internal error")