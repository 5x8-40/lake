"""Internal D8c read API. This module never opens a Store or Admin connection."""

import re
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Annotated, Any

import msgspec

from kvcm.index.config import StaleView
from kvcm.index.table import IndexTable

_DIGEST = re.compile("[0-9a-f]{64}")
_MAX_BODY = 2 << 20
_MAX_BLOCKS = 1024
_TokenIds = list[Annotated[int, msgspec.Meta(ge=0, lt=2**31)]]


class Candidate(msgspec.Struct, forbid_unknown_fields=True):
    instance_id: str
    generation: str


class Request(msgspec.Struct, forbid_unknown_fields=True):
    decision_id: str
    layout_id: str
    candidates: list[Candidate]
    token_ids: list[int] | msgspec.UnsetType = msgspec.UNSET
    seq_hashes: list[str] | msgspec.UnsetType = msgspec.UNSET
    include_ranges: bool = True


def _record_scanned(digests: Iterable[bytes], scanned: list[bytes]) -> Iterator[bytes]:
    """Sampling must not force the rest of a lazy prefix chain."""
    for digest in digests:
        scanned.append(digest)
        yield digest


class IndexHTTP(ThreadingHTTPServer):
    request_queue_size = 128

    def __init__(
        self,
        address: tuple[str, int],
        table: IndexTable,
        ready: Callable[[], bool],
        status: Callable[[], dict[str, Any]],
        sample: Callable[[int, list[bytes]], None] | None = None,
    ):
        self.table = table
        self.ready = ready
        self.status = status
        self.sample = sample
        self.metrics: Counter[int] = Counter()
        self._connections = threading.BoundedSemaphore(128)
        super().__init__(address, Handler)

    def process_request(self, request, client_address) -> None:
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def query(self, path: str, req: Request) -> tuple[int, dict[str, Any]]:
        layout = self.table.layout
        if req.layout_id != layout.layout_id:
            return 409, {"error": {"code": "LAYOUT_MISMATCH"}}
        targets = [(item.instance_id, item.generation) for item in req.candidates]
        if (
            not req.decision_id
            or not 1 <= len(targets) <= 64
            or len({name for name, _ in targets}) != len(targets)
            or any(not name or not generation for name, generation in targets)
        ):
            raise ValueError("bad candidate or decision")
        if path == "/query":
            if req.token_ids is msgspec.UNSET or req.seq_hashes is not msgspec.UNSET:
                raise ValueError("expected token_ids")
            count = len(req.token_ids) // layout.block_size
        else:
            if req.seq_hashes is msgspec.UNSET or req.token_ids is not msgspec.UNSET:
                raise ValueError("expected seq_hashes")
            count = len(req.seq_hashes)
        if count > _MAX_BLOCKS or count * len(targets) * layout.slices > 524288:
            return 413, {"error": {"code": "SIZE_LIMIT"}}
        chain: Iterable[bytes]
        if req.token_ids is not msgspec.UNSET:
            # Check bounds in C after framing, layout and size checks so errors
            # retain the original decision_id and HTTP status precedence.
            tokens = msgspec.convert(req.token_ids, type=_TokenIds, strict=True)
            chain = layout.iter_validated_hashes(tokens)
        else:
            assert req.seq_hashes is not msgspec.UNSET
            if not all(_DIGEST.fullmatch(h) for h in req.seq_hashes):
                raise ValueError("noncanonical digest")
            chain = map(bytes.fromhex, req.seq_hashes)
        scanned: list[bytes] = []
        if req.include_ranges:
            scanned = list(chain)
            chain = scanned
        elif self.sample:
            chain = _record_scanned(chain, scanned)
        if not self.ready():
            return 503, {"error": {"code": "NOT_READY"}}
        view_id = self.table.view_id
        result = self.table.query(
            req.layout_id, chain, targets, include_ranges=req.include_ranges
        )
        if view_id != self.table.view_id or not self.ready():
            raise StaleView()
        if self.sample and scanned:
            self.sample(view_id, scanned)
        return 200, result


class Handler(BaseHTTPRequestHandler):
    server: IndexHTTP
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 10

    def log_message(self, format, *args):
        pass  # Never log request content.

    def _reply(self, code: int, data: dict) -> None:
        body = msgspec.json.encode(data)
        self.server.metrics[code] += 1
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._reply(400, {"error": {"code": "INVALID_ARGUMENT"}})
            return
        if self.path == "/live":
            self._reply(200, {"live": True})
        elif self.path == "/ready":
            ready = self.server.ready()
            self._reply(200 if ready else 503, {"ready": ready})
        elif self.path == "/status":
            self._reply(200, dict(self.server.status(), http=dict(self.server.metrics)))
        else:
            self._reply(404, {"error": {"code": "NOT_FOUND"}})

    def do_POST(self) -> None:
        if self.path not in ("/query", "/query_by_hash"):
            self.close_connection = True
            self._reply(404, {"error": {"code": "NOT_FOUND"}})
            return
        decision = ""
        try:
            lengths = self.headers.get_all("Content-Length") or []
            if (
                len(lengths) != 1
                or self.headers.get("Transfer-Encoding")
                or not lengths[0].isdigit()
            ):
                raise ValueError("invalid framing")
            size = int(lengths[0])
            if size > _MAX_BODY:
                self.close_connection = True
                self._reply(413, {"error": {"code": "SIZE_LIMIT"}})
                return
            req = msgspec.json.decode(self.rfile.read(size), type=Request)
            decision = req.decision_id
            code, result = self.server.query(self.path, req)
        except (ValueError, msgspec.DecodeError):
            self.close_connection = True
            code, result = 400, {"error": {"code": "INVALID_ARGUMENT"}}
        except StaleView:
            code, result = 503, {"error": {"code": "STALE_VIEW"}}
        result["decision_id"] = decision
        result["layout_id"] = self.server.table.layout.layout_id
        self._reply(code, result)
