"""Unit tests for SmartQuarry incremental sync and persistent FIFO DispatchQueue."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from dispatch_queue import DispatchQueue
from smart_quarry import (
    compute_record_fingerprint,
    get_record_timestamp_ms,
    is_valid_dispatch,
    map_smartquarry_record,
)


def _make_item(
    dc_id: int,
    vehicle: str = "TS08UL3096",
    net_wt: float = 25.5,
    pass_no: str = "TMGA100",
    party: str = "KLC Constructions",
    ts_ms: int | None = None,
) -> dict:
    if ts_ms is None:
        ts_ms = int(time.time() * 1000)
    return {
        "Id": dc_id,
        "VehicleNo": vehicle,
        "NetWeight": net_wt,
        "GrossWeight": net_wt + 14.0,
        "TareWeight": 14.0,
        "PassNo": pass_no,
        "PartyName": party,
        "LocationName": "Kukatpally",
        "Material": "M-Sand",
        "CreatedDate": f"/Date({ts_ms})/",
        "GrossDate": f"/Date({ts_ms})/",
        "CrusherName": "Bandamadaram",
        "TripStatus": "Regular",
    }


class TestDispatchQueue(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.storage = Path(self.tmp_dir.name)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_pass_no_zero_falls_back_to_id(self):
        item = _make_item(100142628702, pass_no="0")
        mapped = map_smartquarry_record(item)
        self.assertEqual(mapped["pass_no"], "100142628702")
        self.assertEqual(mapped["dc_id"], "100142628702")
        self.assertEqual(mapped["distance_km"], "")

        mapped_manual = map_smartquarry_record(
            item,
            driver_record={"driver": "RAJU", "license": "DL123", "driver_mobile": "9999999999", "distance_km": "99"},
            distance_km="37",
        )
        self.assertEqual(mapped_manual["distance_km"], "37")

    def test_invalid_and_cancelled_filtered(self):
        neg = _make_item(1, net_wt=-0.05)
        cancel = _make_item(2, net_wt=12.0, party="CANCEL CUSTOMER ALL PLANES Billing")
        valid = _make_item(3, net_wt=20.0)

        self.assertFalse(is_valid_dispatch(neg)[0])
        self.assertFalse(is_valid_dispatch(cancel)[0])
        self.assertTrue(is_valid_dispatch(valid)[0])

        dq = DispatchQueue("Bandamadaram", storage_dir=self.storage)
        res = dq.enqueue_batch([neg, cancel, valid])
        self.assertEqual(res["ignored_invalid"], 2)
        self.assertEqual(res["enqueued"], 1)
        self.assertEqual(len(dq.get_queued()), 1)

    def test_latest_and_updated_on_top_ordering(self):
        now_ms = int(time.time() * 1000)
        d1 = _make_item(101, ts_ms=now_ms - 60_000, pass_no="P101")
        d2 = _make_item(102, ts_ms=now_ms - 30_000, pass_no="P102")
        d3 = _make_item(103, ts_ms=now_ms - 10_000, pass_no="P103")

        dq = DispatchQueue("Bandamadaram", storage_dir=self.storage)
        # Initial batch places newest dispatch (103) at the TOP of the queue
        res1 = dq.enqueue_batch([d2, d1, d3])
        self.assertEqual(res1["enqueued"], 3)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["103", "102", "101"])

        # Re-sync same data -> unchanged, order preserved
        res2 = dq.enqueue_batch([d3, d2, d1])
        self.assertEqual(res2["enqueued"], 0)
        self.assertEqual(res2["updated"], 0)
        self.assertEqual(res2["unchanged"], 3)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["103", "102", "101"])

        # Update d1 weight on SmartQuarry -> updated AND moved to TOP (#1)
        d1_updated = dict(d1, NetWeight=26.75)
        self.assertNotEqual(compute_record_fingerprint(d1), compute_record_fingerprint(d1_updated))
        res3 = dq.enqueue_batch([d1_updated, d2, d3])
        self.assertEqual(res3["updated"], 1)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["101", "103", "102"])
        self.assertEqual(dq.peek_next()["raw"]["NetWeight"], 26.75)

        # Upcoming brand new dispatch d4 arrives -> placed on TOP (#1)
        d4 = _make_item(104, ts_ms=now_ms, pass_no="P104")
        res4 = dq.enqueue_batch([d1_updated, d2, d3, d4])
        self.assertEqual(res4["enqueued"], 1)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["104", "101", "103", "102"])

        # Dequeue top (104) and complete it
        head = dq.dequeue_next()
        self.assertIsNotNone(head)
        self.assertEqual(head["dc_id"], "104")
        self.assertEqual(dq.stats()["processing"], 1)
        dq.mark_completed("104", "pdfs/TP_104.pdf")
        self.assertEqual(dq.stats()["completed"], 1)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["101", "103", "102"])

    def test_persistence_and_interrupted_recovery(self):
        now_ms = int(time.time() * 1000)
        d1 = _make_item(201, ts_ms=now_ms - 20_000)
        d2 = _make_item(202, ts_ms=now_ms - 10_000)

        dq1 = DispatchQueue("Sultanpur", storage_dir=self.storage)
        dq1.enqueue_batch([d1, d2])
        head = dq1.dequeue_next()
        self.assertEqual(head["dc_id"], "202")
        # Simulate crash while 202 is 'processing' -> reload into new DispatchQueue
        dq2 = DispatchQueue("Sultanpur", storage_dir=self.storage)
        # 202 must be recovered back to the front (TOP) of queue!
        self.assertEqual([x["dc_id"] for x in dq2.get_queued()], ["202", "201"])
        self.assertEqual(dq2.stats()["processing"], 0)

    def test_failed_does_not_infinite_loop_and_retries_on_request_or_update(self):
        now_ms = int(time.time() * 1000)
        d1 = _make_item(301, ts_ms=now_ms - 10_000)
        dq = DispatchQueue("Siddapur", storage_dir=self.storage)
        dq.enqueue_batch([d1])

        dq.dequeue_next()
        dq.mark_failed("301", "Timeout")
        self.assertEqual(dq.stats()["queued"], 0)
        self.assertEqual(dq.stats()["failed"], 1)

        # Same payload does not re-queue
        res = dq.enqueue_batch([d1])
        self.assertEqual(res["unchanged"], 1)
        self.assertEqual(dq.stats()["queued"], 0)

        # Manual retry re-queues
        self.assertTrue(dq.retry_item("301"))
        self.assertEqual(dq.stats()["queued"], 1)

        # Fail again, then SmartQuarry updates payload -> auto re-queues
        dq.dequeue_next()
        dq.mark_failed("301", "Portal error")
        d1_updated = dict(d1, PassNo="TMGA999")
        res2 = dq.enqueue_batch([d1_updated])
        self.assertEqual(res2["updated"], 1)
        self.assertEqual(dq.stats()["queued"], 1)

    def test_max_age_window_ignores_old_until_updated(self):
        now_ms = int(time.time() * 1000)
        old_item = _make_item(401, ts_ms=now_ms - 5 * 3600 * 1000)
        recent_item = _make_item(402, ts_ms=now_ms - 10 * 60 * 1000)

        dq = DispatchQueue("Bandamadaram", storage_dir=self.storage)
        res = dq.enqueue_batch([old_item, recent_item], max_age_hours=2.0)
        self.assertEqual(res["ignored_aged"], 1)
        self.assertEqual(res["enqueued"], 1)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["402"])

    def test_unbounded_window_recovers_aged_unprinted_and_keeps_multiple_dcs(self):
        now_ms = int(time.time() * 1000)
        d1 = _make_item(501, ts_ms=now_ms - 6 * 3600 * 1000, pass_no="P501")
        d2 = _make_item(502, ts_ms=now_ms - 4 * 3600 * 1000, pass_no="P502")
        d3 = _make_item(503, ts_ms=now_ms - 5 * 60 * 1000, pass_no="P503")

        dq = DispatchQueue("Mamidipalli", storage_dir=self.storage)
        # First sync with 2h window hides d1, d2 in seen_fingerprints
        res1 = dq.enqueue_batch([d1, d2, d3], max_age_hours=2.0)
        self.assertEqual(res1["ignored_aged"], 2)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["503"])

        # Switching to All Today's Dispatches (max_age_hours=None) + clear_seen recovers d1, d2
        dq.clear_seen_and_resync_window()
        res2 = dq.enqueue_batch([d1, d2, d3], max_age_hours=None)
        self.assertEqual(res2["enqueued"], 2)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["503", "502", "501"])

        # Updating d1 moves it to top with update_count=1 while keeping d3 and d2 in queue
        d1_upd = dict(d1, NetWeight=27.25)
        res3 = dq.enqueue_batch([d1_upd, d2, d3], max_age_hours=None)
        self.assertEqual(res3["updated"], 1)
        queued = dq.get_queued()
        self.assertEqual([x["dc_id"] for x in queued], ["501", "503", "502"])
        self.assertEqual(queued[0]["update_count"], 1)

        # Processing one DC (501) leaves 503 and 502 ready in queue for next click
        picked = dq.dequeue_by_id("501")
        self.assertIsNotNone(picked)
        dq.mark_completed("501", "pdfs/TP_501.pdf")
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["503", "502"])

    def test_restore_all_skipped_and_latest_timestamp(self):
        now_ms = int(time.time() * 1000)
        d1 = _make_item(601, ts_ms=now_ms - 3600 * 1000, pass_no="P601")
        d2 = _make_item(602, ts_ms=now_ms - 1800 * 1000, pass_no="P602")
        # GrossDate newer than CreatedDate -> get_record_timestamp_ms uses GrossDate
        d1["GrossDate"] = f"/Date({now_ms})/"
        self.assertEqual(get_record_timestamp_ms(d1), now_ms)

        dq = DispatchQueue("Sultanpur", storage_dir=self.storage)
        dq.enqueue_batch([d1, d2], max_age_hours=None)
        self.assertEqual(dq.skip_all_queued(), 2)
        self.assertEqual(len(dq.get_queued()), 0)

        restored = dq.restore_all_skipped()
        self.assertEqual(restored, 2)
        self.assertEqual([x["dc_id"] for x in dq.get_queued()], ["601", "602"])


if __name__ == "__main__":
    unittest.main()
