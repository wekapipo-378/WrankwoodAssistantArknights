"""Append-only, thread-safe run recorder for post-run review (JSONL + UTF-8-BOM CSV)."""

from __future__ import annotations

import csv
import json
import os
import threading
from datetime import datetime
from typing import Any, TextIO

from waa.domain.events import RuntimeEvent
from waa.domain.state import ClockSnapshot
from waa.paths import app_root

CLOCK_FIELDS: tuple[str, ...] = (
    "sample_ts",
    "pkt_seq",
    "frame",
    "uncertainty",
    "in_battle",
    "armed",
    "running",
    "speed_m",
    "bullet",
    "neg_cost",
    "phase",
    "cycle_len",
    "rate_percent",
    "bar_width",
    "source",
    "warn",
)

PAUSE_FIELDS: tuple[str, ...] = (
    "time",
    "action_id",
    "index",
    "kind",
    "target",
    "trigger",
    "landing",
    "latency",
    "lead",
    "lead_s",
    "speed_m",
)


def _default_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


class RunRecorder:
    """Thread-safe append-only recorder for a single axis execution session.

    Files written inside `run_dir` (default: `app_root()/out/runs/<stamp>/`):
      - `events.jsonl`   (UTF-8 JSON lines of `RuntimeEvent`)
      - `clock.csv`      (UTF-8 with BOM for Windows Excel)
      - `pause_log.csv`  (UTF-8 with BOM for Windows Excel)
    """

    def __init__(
        self,
        run_dir: str | None = None,
        *,
        stamp: str | None = None,
        auto_flush: bool = True,
    ) -> None:
        if run_dir is not None:
            self.run_dir = os.path.abspath(run_dir)
        else:
            folder = stamp or _default_stamp()
            self.run_dir = os.path.abspath(os.path.join(app_root(), "out", "runs", folder))

        self.events_path = os.path.join(self.run_dir, "events.jsonl")
        self.clock_path = os.path.join(self.run_dir, "clock.csv")
        self.pause_log_path = os.path.join(self.run_dir, "pause_log.csv")

        self._auto_flush = auto_flush
        self._lock = threading.Lock()
        self._closed = False

        self._events_fh: TextIO | None = None
        self._clock_fh: TextIO | None = None
        self._clock_writer: csv.DictWriter[str] | None = None
        self._pause_fh: TextIO | None = None
        self._pause_writer: csv.DictWriter[str] | None = None

        os.makedirs(self.run_dir, exist_ok=True)

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_events(self) -> TextIO:
        if self._events_fh is None:
            self._events_fh = open(self.events_path, "a", encoding="utf-8", newline="\n")
        return self._events_fh

    def _ensure_csv(
        self,
        path: str,
        fields: tuple[str, ...],
        fh_attr: str,
        writer_attr: str,
    ) -> tuple[TextIO, csv.DictWriter[str]]:
        fh = getattr(self, fh_attr)
        writer = getattr(self, writer_attr)
        if fh is None or writer is None:
            need_header = not os.path.exists(path) or os.path.getsize(path) == 0
            encoding = "utf-8-sig" if need_header else "utf-8"
            fh = open(path, "a", encoding=encoding, newline="")
            writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            if need_header:
                writer.writeheader()
            setattr(self, fh_attr, fh)
            setattr(self, writer_attr, writer)
        return fh, writer

    def record_event(self, evt: RuntimeEvent) -> None:
        """Append a single `RuntimeEvent` as a JSON line to `events.jsonl`."""
        line = json.dumps(evt.to_dict(), ensure_ascii=False) + "\n"
        with self._lock:
            if self._closed:
                return
            fh = self._ensure_events()
            fh.write(line)
            if self._auto_flush:
                fh.flush()

    def record_clock_row(
        self,
        snapshot: ClockSnapshot | None = None,
        /,
        **kwargs: Any,
    ) -> None:
        """Append one clock observation row to `clock.csv`.

        Accepts either a `ClockSnapshot` positional argument, keyword fields, or both
        (keyword arguments override snapshot fields).
        """
        row: dict[str, Any] = {}
        if snapshot is not None:
            for field in CLOCK_FIELDS:
                row[field] = getattr(snapshot, field, "")
        if "ts" in kwargs and "sample_ts" not in kwargs:
            kwargs["sample_ts"] = kwargs.pop("ts")
        row.update(kwargs)

        with self._lock:
            if self._closed:
                return
            fh, writer = self._ensure_csv(
                self.clock_path, CLOCK_FIELDS, "_clock_fh", "_clock_writer"
            )
            writer.writerow(row)
            if self._auto_flush:
                fh.flush()

    def record_pause_sample(
        self,
        *,
        kind: str = "",
        target: int | None = None,
        trigger: int | None = None,
        landing: int | None = None,
        latency: int | None = None,
        lead: int | None = None,
        lead_s: float | None = None,
        action_id: str = "",
        index: int | None = None,
        speed_m: float | None = None,
        ts: float | str | None = None,
    ) -> None:
        """Append one pause latency sample to `pause_log.csv`."""
        if latency is None and trigger is not None and landing is not None:
            latency = landing - trigger
        time_val: Any = ts if ts is not None else datetime.now().isoformat(timespec="milliseconds")

        row = {
            "time": time_val,
            "action_id": action_id,
            "index": index,
            "kind": kind,
            "target": target,
            "trigger": trigger,
            "landing": landing,
            "latency": latency,
            "lead": lead,
            "lead_s": lead_s,
            "speed_m": speed_m,
        }
        with self._lock:
            if self._closed:
                return
            fh, writer = self._ensure_csv(
                self.pause_log_path, PAUSE_FIELDS, "_pause_fh", "_pause_writer"
            )
            writer.writerow(row)
            if self._auto_flush:
                fh.flush()

    def close(self) -> None:
        """Flush and close all open files (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for attr in ("_events_fh", "_clock_fh", "_pause_fh"):
                fh = getattr(self, attr)
                if fh is not None:
                    try:
                        fh.flush()
                    finally:
                        fh.close()
                    setattr(self, attr, None)
            self._clock_writer = None
            self._pause_writer = None

    def __enter__(self) -> RunRecorder:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
