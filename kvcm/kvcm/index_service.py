"""Run one read-only KVCM index replica: python -m kvcm.index_service --config FILE."""

import argparse
import itertools
import json
import logging
import queue
import signal
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import zmq

from kvcm.api.index_http import IndexHTTP
from kvcm.backends.mooncake.admin_main import AdminMainError, MainlineAdmin
from kvcm.engines.vllm.keys import IndexLayout
from kvcm.index.budget import Limits
from kvcm.index.config import TableConfig
from kvcm.index.directory import Directory
from kvcm.index.events import Subscribers
from kvcm.index.reconcile import Reconciler
from kvcm.index.table import IndexTable
from kvcm.instances import IndexInstance


@dataclass(frozen=True)
class Settings:
    layout: IndexLayout
    table: TableConfig
    limits: Limits
    directory: Directory
    admin_url: str
    master_pub: str
    backend_id: str
    ready_pubs: dict[str, str]
    sample_every: int = 0

    @classmethod
    def load(cls, path: Path) -> "Settings":
        data = json.loads(path.read_bytes())
        directory = data.pop("directory")
        members = tuple(IndexInstance(**i) for i in directory.pop("instances"))
        return cls(
            layout=IndexLayout(**data.pop("layout")),
            directory=Directory(instances=members, **directory),
            limits=Limits(**data.pop("limits")),
            table=TableConfig(**data.pop("table")),
            **data,
        )

    def __post_init__(self) -> None:
        url = urlsplit(self.admin_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.port == 0
            or url.path not in ("", "/")
            or url.username is not None
            or url.query
            or url.fragment
        ):
            raise ValueError("admin_url must be an HTTP(S) origin")
        pubs = [self.master_pub, *self.ready_pubs.values()]
        if (
            not isinstance(self.backend_id, str)
            or not self.backend_id
            or len(set(pubs)) != len(pubs)
            or not self.ready_pubs.keys() <= self.directory.by_id.keys()
            or any(not pub.startswith(("tcp://", "ipc://")) for pub in pubs)
        ):
            raise ValueError("invalid publisher registration")
        if type(self.sample_every) is not int or self.sample_every < 0:
            raise ValueError("invalid sample_every")
        if self.layout.slices > 64 or self.layout.block_size > 2**20:
            raise ValueError("unsupported layout dimensions")
        # A single oversize physical key cannot be split at request time.
        key = self.layout.physical_key(bytes(32), self.layout.slices - 1)
        next(self.admin().batches([key]))

    def admin(self) -> MainlineAdmin:
        return MainlineAdmin(self.admin_url, timeout=self.limits.timeout_ms / 1000)


class Replica:
    """One writer thread owns ZMQ, reconciliation and directory publication."""

    def __init__(self, config: Settings, address: tuple[str, int]):
        self.config = config
        self.table = IndexTable(config.layout, config.directory, config.table)
        self.reconcile = Reconciler(self.table, config.admin(), config.limits)
        self.stop = threading.Event()
        self.reload = threading.Event()
        self.ready = False
        self.samples: queue.Queue[tuple[int, list[bytes]]] = queue.Queue(maxsize=64)
        self.seen = itertools.count(1)
        self.sample_drops = 0
        self.http = IndexHTTP(
            address, self.table, lambda: self.ready, self.status, self._sample
        )

    def _sample(self, view_id: int, chain: list[bytes]) -> None:
        every = self.config.sample_every
        if every and next(self.seen) % every == 0:
            try:
                self.samples.put_nowait((view_id, chain))
            except queue.Full:
                self.sample_drops += 1

    def status(self) -> dict[str, Any]:
        directory = self.table.directory
        return dict(
            ready=self.ready,
            layout_id=self.table.layout.layout_id,
            master_epoch=directory.master_epoch,
            directory_epoch=directory.directory_epoch,
            sample_drops=self.sample_drops,
            **self.table.stats(),
            **self.reconcile.stats(),
        )

    def _subscribe(self, config: Settings) -> Subscribers:
        return Subscribers(
            self.reconcile, config.backend_id, config.master_pub, config.ready_pubs
        )

    def _replace(self, path: Path) -> Subscribers:
        next_config = Settings.load(path)
        old = self.config
        if (old.layout, old.limits, old.table) != (
            next_config.layout,
            next_config.limits,
            next_config.table,
        ):
            raise ValueError("layout and resource changes require restart")
        if (old.directory.instances, old.directory.external) != (
            next_config.directory.instances,
            next_config.directory.external,
        ) and next_config.directory.directory_epoch == old.directory.directory_epoch:
            raise ValueError("directory change requires a new directory_epoch")
        if (old.admin_url, old.master_pub, old.backend_id) != (
            next_config.admin_url,
            next_config.master_pub,
            next_config.backend_id,
        ) and next_config.directory.master_epoch == old.directory.master_epoch:
            raise ValueError("Master change requires a new master_epoch")
        self.reconcile.reset(next_config.directory)
        self.reconcile.admin = next_config.admin()
        self.config = next_config
        return self._subscribe(next_config)

    def serve(self, path: Path | None = None) -> None:
        http_thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        http_thread.start()
        subs = None
        try:
            subs = self._subscribe(self.config)
            self.ready = True
            while not self.stop.is_set():
                if self.reload.is_set() and path is not None:
                    self.reload.clear()
                    self.ready = False
                    if subs:
                        subs.close()
                        subs = None
                    try:
                        subs = self._replace(path)
                    except (
                        AdminMainError,
                        OSError,
                        TypeError,
                        KeyError,
                        ValueError,
                        AttributeError,
                        zmq.ZMQError,
                    ):
                        logging.getLogger(__name__).exception(
                            "directory reload failed, fix config and send SIGHUP"
                        )
                        continue
                    self.ready = True
                if not subs:
                    self.stop.wait(0.1)
                    continue
                subs.poll(
                    2 if self.reconcile.batches or not self.samples.empty() else 10
                )
                try:
                    version, chain = self.samples.get_nowait()
                except queue.Empty:
                    pass
                else:
                    if self.table.view_id == version:
                        for digest in chain:
                            self.reconcile.hint(digest)
                self.reconcile.tick()
        finally:
            self.ready = False
            if subs:
                subs.close()
            self.http.shutdown()
            self.http.server_close()
            http_thread.join()
            self.reconcile.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8181)
    args = parser.parse_args()
    replica = Replica(Settings.load(args.config), (args.host, args.port))
    signal.signal(signal.SIGHUP, lambda *_: replica.reload.set())
    signal.signal(signal.SIGTERM, lambda *_: replica.stop.set())
    signal.signal(signal.SIGINT, lambda *_: replica.stop.set())
    print(
        f"index {replica.http.server_address} layout_id={replica.table.layout.layout_id}",
        flush=True,
    )
    replica.serve(args.config)


if __name__ == "__main__":
    main()
