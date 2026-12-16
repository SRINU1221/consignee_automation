"""
dispatch_queue.py — Persistent Thread-Safe Priority Queue & Incremental SmartQuarry Poller
Maintains per-plant queue state on disk so newly arrived or updated SmartQuarry
dispatches are placed at the TOP of the queue and processed latest-first without
duplicates or infinite retries.
"""
from __future__ import annotations

import os
import json
import queue as py_queue
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from smart_quarry import (
    PROCESSED_DCS_DIR,
    SmartQuarryClient,
    compute_record_fingerprint,
    get_record_timestamp_ms,
    is_valid_dispatch,
    load_processed_ids,
    mark_dc_processed,
)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class DispatchQueue:
    """
    Thread-safe, disk-persisted FIFO queue for SmartQuarry dispatches of a single plant.

    Queue lifecycle per dispatch Id:
      queued -> processing -> completed
                           -> failed  (can be retried manually or if updated on SmartQuarry)
                           -> skipped
    """

    def __init__(self, plant_name: str, storage_dir: Path | str = PROCESSED_DCS_DIR):
        self.plant_name = plant_name
        self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^\w\-]", "_", plant_name)
        self.state_path = self.storage_dir / f"queue_{safe_name}.json"

        self._lock = threading.RLock()
        self._pending_deque: deque[str] = deque()
        self._records: Dict[str, dict] = {}
        self._seen_fingerprints: Dict[str, str] = {}
        self._last_sync_at: Optional[str] = None
        self._last_sync_stats: dict = {
            "fetched": 0,
            "enqueued": 0,
            "updated": 0,
            "unchanged": 0,
            "ignored_invalid": 0,
            "ignored_aged": 0,
        }
        self._load()
        self.recover_interrupted_processing()

    def _load(self) -> None:
        with self._lock:
            if not self.state_path.exists():
                return
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                self._records = data.get("records", {})
                self._seen_fingerprints = data.get("seen_fingerprints", {})
                self._last_sync_at = data.get("last_sync_at")
                self._last_sync_stats = data.get("last_sync_stats", self._last_sync_stats)

                raw_order = data.get("queue_order", [])
                # Rebuild deque preserving order, keeping only valid queued entries
                seen_in_q = set()
                ordered_ids = []
                for dc_id in raw_order:
                    dc_id_s = str(dc_id)
                    if dc_id_s in self._records and self._records[dc_id_s].get("status") == "queued":
                        if dc_id_s not in seen_in_q:
                            ordered_ids.append(dc_id_s)
                            seen_in_q.add(dc_id_s)
                # Ensure any queued record missing from queue_order is still included
                for dc_id_s, rec in self._records.items():
                    if rec.get("status") == "queued" and dc_id_s not in seen_in_q:
                        ordered_ids.append(dc_id_s)
                        seen_in_q.add(dc_id_s)

                self._pending_deque = deque(ordered_ids)
            except Exception as e:
                print(f"[DispatchQueue Load Error ({self.plant_name})]: {e}")

    def _save(self) -> None:
        with self._lock:
            payload = {
                "plant_name": self.plant_name,
                "queue_order": list(self._pending_deque),
                "records": self._records,
                "seen_fingerprints": self._seen_fingerprints,
                "last_sync_at": self._last_sync_at,
                "last_sync_stats": self._last_sync_stats,
            }
            tmp_path = self.state_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(str(tmp_path), str(self.state_path))

    def recover_interrupted_processing(self) -> int:
        """Moves any entries left in 'processing' from a crash back to the front of the FIFO queue."""
        with self._lock:
            interrupted = [
                dc_id for dc_id, rec in self._records.items()
                if rec.get("status") == "processing"
            ]
            if not interrupted:
                return 0
            for dc_id in reversed(interrupted):
                rec = self._records[dc_id]
                rec["status"] = "queued"
                rec["updated_at"] = _now_iso()
                if dc_id not in self._pending_deque:
                    self._pending_deque.appendleft(dc_id)
            self._save()
            return len(interrupted)

    def _insert_by_timestamp(self, dc_id: str, item: dict) -> None:
        """Inserts a newly enqueued dispatch newest-first without burying newer queued items."""
        item_ts = get_record_timestamp_ms(item)
        item_id = int(dc_id) if dc_id.isdigit() else 0
        if not item_ts or not self._pending_deque:
            self._pending_deque.appendleft(dc_id)
            return

        order = list(self._pending_deque)
        insert_at = len(order)
        for idx, existing_id in enumerate(order):
            rec = self._records.get(existing_id) or {}
            raw = rec.get("raw") or {}
            rec_ts = get_record_timestamp_ms(raw)
            rec_id = int(existing_id) if str(existing_id).isdigit() else 0
            if (item_ts, item_id) >= (rec_ts, rec_id):
                insert_at = idx
                break
        order.insert(insert_at, dc_id)
        self._pending_deque = deque(order)

    def enqueue(
        self,
        item: dict,
        save: bool = True,
        legacy_processed: Optional[set] = None,
    ) -> str:
        """
        Enqueues a newly discovered dispatch at the TOP of the queue, or updates an existing
        one and moves it to the TOP if SmartQuarry data changed.
        Returns one of: 'enqueued', 'updated', 'unchanged', 'ignored_invalid'.
        """
        with self._lock:
            dc_id = str(item.get("Id") or "").strip()
            if not dc_id:
                return "ignored_invalid"

            fp = compute_record_fingerprint(item)
            existing = self._records.get(dc_id)

            # Fast path: already seen with identical fingerprint and not in active records
            if existing is None and self._seen_fingerprints.get(dc_id) == fp:
                return "unchanged"

            valid, invalid_reason = is_valid_dispatch(item)
            if not valid:
                # Track fingerprint so we only re-evaluate if SmartQuarry updates it (e.g. gross weighment completes)
                self._seen_fingerprints[dc_id] = fp
                # If a previously queued item became cancelled/invalid on SmartQuarry, remove from active queue
                if existing and existing.get("status") == "queued":
                    existing["status"] = "skipped"
                    existing["last_error"] = invalid_reason
                    existing["updated_at"] = _now_iso()
                    existing["raw"] = item
                    existing["fingerprint"] = fp
                    if dc_id in self._pending_deque:
                        self._pending_deque.remove(dc_id)
                if save:
                    self._save()
                return "ignored_invalid"

            # Check legacy processed_dcs store
            if legacy_processed is None:
                legacy_processed = load_processed_ids(self.plant_name, storage_dir=self.storage_dir)
            pass_no = str(item.get("PassNo") or "").strip()
            if dc_id in legacy_processed or (pass_no and pass_no != "0" and pass_no in legacy_processed):
                self._seen_fingerprints[dc_id] = fp
                if dc_id not in self._records:
                    self._records[dc_id] = {
                        "dc_id": dc_id,
                        "plant": self.plant_name,
                        "raw": item,
                        "fingerprint": fp,
                        "status": "completed",
                        "enqueued_at": _now_iso(),
                        "updated_at": _now_iso(),
                        "started_at": None,
                        "completed_at": _now_iso(),
                        "attempts": 1,
                        "last_error": "",
                        "pdf_path": "",
                    }
                    if save:
                        self._save()
                return "unchanged"

            existing = self._records.get(dc_id)
            if existing is None:
                # Check if previously seen as baseline/aged-out with same fingerprint
                if self._seen_fingerprints.get(dc_id) == fp:
                    return "unchanged"

                now = _now_iso()
                self._records[dc_id] = {
                    "dc_id": dc_id,
                    "plant": self.plant_name,
                    "raw": item,
                    "fingerprint": fp,
                    "status": "queued",
                    "enqueued_at": now,
                    "updated_at": now,
                    "started_at": None,
                    "completed_at": None,
                    "attempts": 0,
                    "update_count": 0,
                    "last_error": "",
                    "pdf_path": "",
                }
                self._seen_fingerprints[dc_id] = fp
                self._insert_by_timestamp(dc_id, item)
                if save:
                    self._save()
                return "enqueued"

            # Already in records: check if SmartQuarry payload actually updated
            if existing.get("fingerprint") == fp:
                return "unchanged"

            # Payload changed on SmartQuarry
            existing["raw"] = item
            existing["fingerprint"] = fp
            existing["updated_at"] = _now_iso()
            self._seen_fingerprints[dc_id] = fp

            status = existing.get("status")
            if status in ("queued", "failed", "skipped"):
                # Place updated record at the TOP of the queue while keeping all other queued DCs
                existing["status"] = "queued"
                existing["last_error"] = ""
                existing["update_count"] = int(existing.get("update_count") or 0) + 1
                if dc_id in self._pending_deque:
                    self._pending_deque.remove(dc_id)
                self._pending_deque.appendleft(dc_id)

            if save:
                self._save()
            return "updated"

    def enqueue_batch(
        self,
        items: List[dict],
        max_age_hours: Optional[float] = None,
        baseline_only: bool = False,
    ) -> dict:
        """
        Processes a batch of SmartQuarry records in chronological order (oldest -> newest)
        so that each appendleft leaves the newest / latest-updated dispatch at the TOP of the queue.
        Records outside max_age_hours (on first encounter) or when baseline_only=True are marked
        as seen without entering the processing queue.
        """
        with self._lock:
            ordered = sorted(
                items,
                key=lambda x: (get_record_timestamp_ms(x), int(x.get("Id") or 0)),
            )

            cutoff_ms = 0
            if max_age_hours is not None and max_age_hours >= 0:
                cutoff_ms = int((time.time() - max_age_hours * 3600.0) * 1000.0)

            counts = {
                "fetched": len(ordered),
                "enqueued": 0,
                "updated": 0,
                "unchanged": 0,
                "ignored_invalid": 0,
                "ignored_aged": 0,
            }
            legacy_processed = load_processed_ids(self.plant_name, storage_dir=self.storage_dir)
            state_dirty = not self.state_path.exists()

            for item in ordered:
                dc_id = str(item.get("Id") or "").strip()
                if not dc_id:
                    counts["ignored_invalid"] += 1
                    continue

                fp = compute_record_fingerprint(item)
                already_known = (dc_id in self._records) or (dc_id in self._seen_fingerprints)

                if not already_known:
                    if baseline_only:
                        self._seen_fingerprints[dc_id] = fp
                        counts["ignored_aged"] += 1
                        state_dirty = True
                        continue
                    if cutoff_ms > 0:
                        ts_ms = get_record_timestamp_ms(item)
                        if ts_ms and ts_ms < cutoff_ms:
                            self._seen_fingerprints[dc_id] = fp
                            counts["ignored_aged"] += 1
                            state_dirty = True
                            continue

                res = self.enqueue(item, save=False, legacy_processed=legacy_processed)
                counts[res] = counts.get(res, 0) + 1
                if res != "unchanged":
                    state_dirty = True

            self._last_sync_at = _now_iso()
            self._last_sync_stats = counts
            if state_dirty:
                self._save()
            return counts

    def sync_from_smartquarry(
        self,
        client: Optional[SmartQuarryClient] = None,
        date_str: Optional[str] = None,
        max_age_hours: Optional[float] = None,
        baseline_only: bool = False,
    ) -> dict:
        """Fetches live dispatches from SmartQuarry for this plant and merges updates into the queue."""
        sq_client = client or SmartQuarryClient.get_instance()
        items = sq_client.fetch_dispatches(self.plant_name, date_str=date_str)
        return self.enqueue_batch(items, max_age_hours=max_age_hours, baseline_only=baseline_only)

    def peek_next(self) -> Optional[dict]:
        """Returns the next queued entry at the head of the FIFO queue without dequeuing it."""
        with self._lock:
            while self._pending_deque:
                head_id = self._pending_deque[0]
                rec = self._records.get(head_id)
                if rec and rec.get("status") == "queued":
                    return rec
                self._pending_deque.popleft()
            return None

    def dequeue_next(self) -> Optional[dict]:
        """Dequeues the head entry from the FIFO queue and marks it 'processing'."""
        with self._lock:
            while self._pending_deque:
                dc_id = self._pending_deque.popleft()
                rec = self._records.get(dc_id)
                if rec and rec.get("status") == "queued":
                    rec["status"] = "processing"
                    rec["started_at"] = _now_iso()
                    rec["updated_at"] = rec["started_at"]
                    rec["attempts"] = int(rec.get("attempts") or 0) + 1
                    self._save()
                    return rec
            self._save()
            return None

    def dequeue_by_id(self, dc_id: str) -> Optional[dict]:
        """Moves a specific queued entry out of the queue into 'processing'."""
        with self._lock:
            dc_id_s = str(dc_id).strip()
            rec = self._records.get(dc_id_s)
            if not rec or rec.get("status") not in ("queued", "failed", "skipped"):
                return None
            if dc_id_s in self._pending_deque:
                self._pending_deque.remove(dc_id_s)
            rec["status"] = "processing"
            rec["started_at"] = _now_iso()
            rec["updated_at"] = rec["started_at"]
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
            rec["last_error"] = ""
            self._save()
            return rec

    def mark_completed(self, dc_id: str, pdf_path: str = "") -> bool:
        with self._lock:
            dc_id_s = str(dc_id).strip()
            rec = self._records.get(dc_id_s)
            if dc_id_s in self._pending_deque:
                self._pending_deque.remove(dc_id_s)
            if rec:
                rec["status"] = "completed"
                rec["completed_at"] = _now_iso()
                rec["updated_at"] = rec["completed_at"]
                rec["pdf_path"] = str(pdf_path or "")
                rec["last_error"] = ""
            mark_dc_processed(self.plant_name, dc_id_s, storage_dir=self.storage_dir)
            self._save()
            return rec is not None

    def mark_failed(self, dc_id: str, error: str = "") -> bool:
        with self._lock:
            dc_id_s = str(dc_id).strip()
            rec = self._records.get(dc_id_s)
            if dc_id_s in self._pending_deque:
                self._pending_deque.remove(dc_id_s)
            if not rec:
                return False
            rec["status"] = "failed"
            rec["updated_at"] = _now_iso()
            rec["last_error"] = error or "Automation failed"
            self._save()
            return True

    def retry_item(self, dc_id: str) -> bool:
        """Re-enqueues a failed or skipped item at the TOP of the queue."""
        with self._lock:
            dc_id_s = str(dc_id).strip()
            rec = self._records.get(dc_id_s)
            if not rec or rec.get("status") not in ("failed", "skipped"):
                return False
            rec["status"] = "queued"
            rec["updated_at"] = _now_iso()
            rec["last_error"] = ""
            if dc_id_s in self._pending_deque:
                self._pending_deque.remove(dc_id_s)
            self._pending_deque.appendleft(dc_id_s)
            self._save()
            return True

    def skip_item(self, dc_id: str, reason: str = "Skipped by operator") -> bool:
        with self._lock:
            dc_id_s = str(dc_id).strip()
            rec = self._records.get(dc_id_s)
            if not rec:
                return False
            if dc_id_s in self._pending_deque:
                self._pending_deque.remove(dc_id_s)
            rec["status"] = "skipped"
            rec["updated_at"] = _now_iso()
            rec["last_error"] = reason
            self._save()
            return True

    def skip_all_queued(self, reason: str = "Backlog skipped by operator") -> int:
        with self._lock:
            count = 0
            while self._pending_deque:
                dc_id_s = self._pending_deque.popleft()
                rec = self._records.get(dc_id_s)
                if rec and rec.get("status") == "queued":
                    rec["status"] = "skipped"
                    rec["updated_at"] = _now_iso()
                    rec["last_error"] = reason
                    count += 1
            self._save()
            return count

    def restore_all_skipped(self) -> int:
        """Restores all skipped dispatches back into the active queue (newest first)."""
        with self._lock:
            skipped = [
                rec for rec in self._records.values()
                if rec.get("status") == "skipped"
            ]
            if not skipped:
                return 0
            # Sort oldest -> newest so appendleft leaves newest at the TOP
            skipped.sort(
                key=lambda r: (
                    get_record_timestamp_ms(r.get("raw") or {}),
                    int(r.get("dc_id") or 0),
                )
            )
            count = 0
            for rec in skipped:
                dc_id_s = str(rec["dc_id"])
                valid, _ = is_valid_dispatch(rec.get("raw") or {})
                if not valid:
                    continue
                rec["status"] = "queued"
                rec["updated_at"] = _now_iso()
                rec["last_error"] = ""
                if dc_id_s in self._pending_deque:
                    self._pending_deque.remove(dc_id_s)
                self._pending_deque.appendleft(dc_id_s)
                count += 1
            self._save()
            return count

    def clear_seen_and_resync_window(self) -> None:
        """Clears non-completed aged/baseline seen markers so a wider window can be pulled."""
        with self._lock:
            active_ids = set(self._records.keys())
            self._seen_fingerprints = {
                k: v for k, v in self._seen_fingerprints.items() if k in active_ids
            }
            self._save()

    def get_queued(self) -> List[dict]:
        """Returns queued items in exact FIFO processing order (head first)."""
        with self._lock:
            return [
                self._records[dc_id]
                for dc_id in self._pending_deque
                if dc_id in self._records and self._records[dc_id].get("status") == "queued"
            ]

    def get_processing(self) -> List[dict]:
        with self._lock:
            return [r for r in self._records.values() if r.get("status") == "processing"]

    def get_completed(self, limit: int = 50) -> List[dict]:
        with self._lock:
            items = [r for r in self._records.values() if r.get("status") == "completed"]
            items.sort(key=lambda r: r.get("completed_at") or r.get("updated_at") or "", reverse=True)
            return items[:limit]

    def get_failed(self, limit: int = 50) -> List[dict]:
        with self._lock:
            items = [r for r in self._records.values() if r.get("status") == "failed"]
            items.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
            return items[:limit]

    def get_skipped(self, limit: int = 50) -> List[dict]:
        with self._lock:
            items = [r for r in self._records.values() if r.get("status") == "skipped"]
            items.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
            return items[:limit]

    def stats(self) -> dict:
        with self._lock:
            counts = {"queued": 0, "processing": 0, "completed": 0, "failed": 0, "skipped": 0}
            for rec in self._records.values():
                s = rec.get("status", "")
                if s in counts:
                    counts[s] += 1
            return {
                **counts,
                "seen_total": len(self._seen_fingerprints),
                "last_sync_at": self._last_sync_at,
                "last_sync_stats": dict(self._last_sync_stats),
            }


_QUEUE_REGISTRY_LOCK = threading.Lock()
_QUEUE_REGISTRY: Dict[str, DispatchQueue] = {}


def get_dispatch_queue(plant_name: str, storage_dir: Path | str = PROCESSED_DCS_DIR) -> DispatchQueue:
    """Returns a singleton DispatchQueue instance per plant."""
    key = f"{Path(storage_dir).resolve()}::{plant_name}"
    with _QUEUE_REGISTRY_LOCK:
        if key not in _QUEUE_REGISTRY:
            _QUEUE_REGISTRY[key] = DispatchQueue(plant_name=plant_name, storage_dir=storage_dir)
        return _QUEUE_REGISTRY[key]


class SmartQuarryPoller:
    """
    Background daemon thread that pulls updated dispatches from SmartQuarry into
    the active plant's DispatchQueue without blocking the Streamlit UI thread.
    """

    def __init__(
        self,
        plant_name: str,
        poll_interval_sec: float = 2.0,
        max_age_hours: Optional[float] = None,
    ):
        self._lock = threading.Lock()
        self.plant_name = plant_name
        self.poll_interval_sec = poll_interval_sec
        self.max_age_hours = max_age_hours
        self.baseline_only = False
        self.log_queue: py_queue.Queue = py_queue.Queue()

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._unbounded_synced_plants: set[str] = set()
        self.syncing = False
        self.last_error = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="SmartQuarryPoller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)

    def configure(self, plant_name: str, max_age_hours: Optional[float], baseline_only: bool = False) -> None:
        with self._lock:
            changed = (self.plant_name != plant_name) or (self.max_age_hours != max_age_hours)
            self.plant_name = plant_name
            self.max_age_hours = max_age_hours
            self.baseline_only = baseline_only
            if max_age_hours is not None:
                self._unbounded_synced_plants.discard(plant_name)
        if changed:
            self.trigger_now()

    def trigger_now(self) -> None:
        self._wake_event.set()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                plant = self.plant_name
                max_age = self.max_age_hours
                baseline = self.baseline_only
                need_unbounded_clear = (
                    max_age is None
                    and not baseline
                    and plant not in self._unbounded_synced_plants
                )

            try:
                self.syncing = True
                dq = get_dispatch_queue(plant)
                if need_unbounded_clear:
                    dq.clear_seen_and_resync_window()
                    with self._lock:
                        self._unbounded_synced_plants.add(plant)
                res = dq.sync_from_smartquarry(
                    max_age_hours=max_age,
                    baseline_only=baseline,
                )
                self.last_error = ""
                added = res.get("enqueued", 0)
                updated = res.get("updated", 0)
                if added > 0 or updated > 0:
                    q_len = dq.stats()["queued"]
                    self.log_queue.put(
                        f"🔄 [SmartQuarry] {plant}: +{added} new, ~{updated} updated (FIFO Queue: {q_len})"
                    )
            except Exception as e:
                err_str = str(e)
                if err_str != self.last_error:
                    self.last_error = err_str
                    self.log_queue.put(f"⚠️ [SmartQuarry Sync Error] {plant}: {err_str}")
            finally:
                self.syncing = False

            # After an initial baseline-only sweep, revert to live enqueue mode
            if baseline:
                with self._lock:
                    self.baseline_only = False

            self._wake_event.wait(timeout=self.poll_interval_sec)
            self._wake_event.clear()
