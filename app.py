"""
app.py — Multi-Plant Autonomous Transit Pass Automation Dashboard (Streamlit)
Implements:
1. Plant-isolated login and session management (each plant logs in with its own credentials).
2. Incremental SmartQuarry polling backed by a persistent FIFO DispatchQueue per plant.
3. Autonomous Auto-Pilot: Dequeues pending dispatches in FIFO order, auto-generates royalty,
   and saves each generated transit pass PDF locally.
4. Live queue monitoring (Queued / Processing / Completed / Failed) and manual backup upload.
"""
from __future__ import annotations

import os
import queue
import time
from pathlib import Path

import streamlit as st

import config
from automation import PlaywrightWorker
from dispatch_queue import DispatchQueue, SmartQuarryPoller, get_dispatch_queue
from excel_processor import load_records
from smart_quarry import KNOWN_CRUSHERS, map_smartquarry_record

# ─────────────────────────────────────────────────────────────────────────────
#  Page config + CSS
# ─────────────────────────────────────────────────────────────────────────────

st.set_page_config(
    page_title="Transit Pass Automation — Telangana Mines",
    page_icon="🚛",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&display=swap');
html,body,[class*="css"]{ font-family:'Inter',sans-serif; }

.stApp{
  background:linear-gradient(135deg,#0f172a 0%,#1e293b 50%,#0f172a 100%);
  min-height:100vh;
}
.hdr{
  background:linear-gradient(90deg,#0f4c81 0%,#1565c0 50%,#1976d2 100%);
  border-radius:16px;padding:22px 28px;margin-bottom:20px;
  display:flex;align-items:center;justify-content:space-between;
  box-shadow:0 8px 32px rgba(21,101,192,.4);
}
.hdr-title{font-size:1.8rem;font-weight:700;color:#fff;margin:0}
.hdr-sub{color:rgba(255,255,255,.8);font-size:.88rem;margin-top:4px}
.hdr-badge{
  background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.3);
  border-radius:50px;padding:6px 18px;color:#fff;font-size:.85rem;font-weight:600;
}
.card{
  background:rgba(30,41,59,.85);border:1px solid rgba(255,255,255,.08);
  border-radius:14px;padding:20px;margin-bottom:18px;
  backdrop-filter:blur(20px);box-shadow:0 4px 24px rgba(0,0,0,.3);
}
.card-title{
  font-size:.88rem;font-weight:700;color:#94a3b8;
  text-transform:uppercase;letter-spacing:1px;margin-bottom:14px;
}
.log-box{
  background:rgba(10,15,30,.97);border:1px solid rgba(255,255,255,.06);
  border-radius:10px;padding:14px;height:380px;overflow-y:auto;
  font-family:'Courier New',monospace;font-size:.8rem;line-height:1.65;color:#94a3b8;
}
.ok{color:#34d399} .err{color:#f87171} .warn{color:#fbbf24} .info{color:#60a5fa}

.autopilot-box{
  background:linear-gradient(135deg,rgba(16,185,129,.15),rgba(5,150,105,.05));
  border:2px solid #10b981;border-radius:12px;padding:16px 20px;margin-bottom:16px;
}
.autopilot-idle{
  background:rgba(30,41,59,.6);border:1.5px solid rgba(255,255,255,.1);
  border-radius:12px;padding:16px 20px;margin-bottom:16px;
}
.autopilot-title{font-size:1.05rem;font-weight:700;color:#34d399;margin-bottom:4px}
.autopilot-sub{font-size:.85rem;color:#cbd5e1}

.otp-section{border-radius:12px;padding:16px;margin-top:14px;border:2px solid #fbbf24;background:rgba(251,191,36,.1)}
.otp-label{color:#fbbf24;font-weight:700;margin-bottom:6px}

.stButton>button,.stFormSubmitButton>button{font-family:'Inter',sans-serif!important;font-weight:600!important;border-radius:10px!important}
div[data-testid*="Label"] p { color:#fbbf24!important; font-weight:500!important; }
</style>
""", unsafe_allow_html=True)

SYNC_SCOPE_OPTIONS = {
    "All Today's Dispatches": None,
    "Recent (Last 2 Hours)": 2.0,
    "Live Updates Only (From Now)": 0.0,
}

# ─────────────────────────────────────────────────────────────────────────────
#  Session State Initialization
# ─────────────────────────────────────────────────────────────────────────────


def _init():
    defs: dict = {
        "current_plant":    "Bandamadaram",
        "logged_in":        False,
        "logging_in":       False,
        "extracted_dc":     None,
        "distance_km":      "",
        "distance_input_key": 0,
        "dc_uploader_key":  0,
        "driver_row_index": 0,
        "processing":       False,
        "log_lines":        [],
        "pdf_files":        [],
        "pdf_folder":       config.PDF_SAVE_FOLDER,
        "username":         "",
        "headless":         False,
        "otp_requested":    False,
        "otp_submitted":    False,
        "worker":           None,
        "poller":           None,
        "last_success_pdf": None,
        "last_completed_info": "",
        "last_seen_queue_sig": "",
        "autopilot":        False,
        "active_pass_id":   "",
        "sync_scope":       "All Today's Dispatches",
        "prev_sync_scope":  "All Today's Dispatches",
        "popup_modal":      None,
        "queue_page":       0,
    }
    for k, v in defs.items():
        if k not in st.session_state:
            st.session_state[k] = v


_init()

# Ensure background SmartQuarryPoller is running for the active plant
if st.session_state.poller is None:
    poller = SmartQuarryPoller(
        plant_name=st.session_state.current_plant,
        poll_interval_sec=2.0,
        max_age_hours=SYNC_SCOPE_OPTIONS[st.session_state.sync_scope],
    )
    poller.start()
    st.session_state.poller = poller
else:
    st.session_state.poller.poll_interval_sec = 2.0

# ─────────────────────────────────────────────────────────────────────────────
#  Helpers: Drain Logs & Queue Dispatching
# ─────────────────────────────────────────────────────────────────────────────


def _append_log(line: str) -> None:
    st.session_state.log_lines.append(line)
    if len(st.session_state.log_lines) > 400:
        st.session_state.log_lines = st.session_state.log_lines[-300:]


def _drain_poller_logs() -> bool:
    poller: SmartQuarryPoller | None = st.session_state.poller
    if not poller:
        return False
    got_any = False
    while True:
        try:
            msg = poller.log_queue.get_nowait()
            _append_log(msg)
            got_any = True
        except queue.Empty:
            break
    return got_any


def drain_worker_logs(rerun: bool = True) -> bool:
    needs_rerun = False
    if _drain_poller_logs():
        needs_rerun = True
    dq = get_dispatch_queue(st.session_state.current_plant)

    if st.session_state.worker:
        q = st.session_state.worker.log_queue
        while True:
            try:
                msg = q.get_nowait()
            except queue.Empty:
                break

            if msg == "__OTP_REQUESTED__":
                st.session_state.otp_requested = True
                st.session_state.otp_submitted = False
                _append_log("📲 OTP code sent by Mines portal.")
                needs_rerun = True

            elif msg == "__LOGIN_SUCCESS__":
                st.session_state.logged_in = True
                st.session_state.logging_in = False
                st.session_state.otp_requested = False
                st.toast(f"🔑 Logged in successfully for {st.session_state.current_plant}!", icon="✅")
                needs_rerun = True

            elif msg == "__LOGIN_FAILED__" or msg.startswith("__LOGIN_FAILED__"):
                err_detail = msg[len("__LOGIN_FAILED__"):].strip() or "Login failed. Check credentials/OTP."
                st.session_state.logging_in = False
                st.session_state.otp_requested = False
                st.session_state.otp_submitted = False
                st.session_state.popup_modal = {
                    "kind": "error",
                    "title": "Mines Portal Login Error",
                    "message": err_detail,
                    "vehicle_no": "",
                    "dc_id": "",
                }
                if st.session_state.worker:
                    st.session_state.worker.stop()
                    st.session_state.worker = None
                needs_rerun = True

            elif msg.startswith("__PROCESS_SUCCESS__"):
                pdf_path = msg[len("__PROCESS_SUCCESS__"):]
                dc_id = st.session_state.active_pass_id
                veh_no = (st.session_state.extracted_dc or {}).get("vehicle_no", "")
                pdf_name = Path(pdf_path).name if pdf_path else "Transit Pass PDF"
                st.session_state.processing = False
                if pdf_path and pdf_path not in st.session_state.pdf_files:
                    st.session_state.pdf_files.append(pdf_path)
                st.toast("📄 PDF generated successfully!", icon="✅")

                if dc_id:
                    dq.mark_completed(dc_id, pdf_path)

                if pdf_path:
                    _append_log(f"💾 Saved PDF locally → {pdf_path}")
                _append_log("🛑 PDF generated! Automation stopped at e-Trans (Approved Permits) — ready for next DC.")

                st.session_state.driver_row_index += 1
                st.session_state.last_completed_info = (
                    f"PDF generated ({pdf_name}) — "
                    "automation stopped at e-Trans (Approved Permits). Click any DC in the queue to process the next PDF."
                )
                st.session_state.popup_modal = {
                    "kind": "success",
                    "title": "PDF Generated Successfully",
                    "message": "PDF generated successfully!",
                    "vehicle_no": veh_no,
                    "dc_id": dc_id,
                    "pdf_path": pdf_path,
                    "pdf_name": pdf_name,
                }
                st.session_state.active_pass_id = ""
                st.session_state.extracted_dc = None
                st.session_state.last_success_pdf = pdf_path
                st.session_state.distance_km = ""
                st.session_state.distance_input_key += 1
                st.session_state.dc_uploader_key += 1
                if st.session_state.poller:
                    st.session_state.poller.trigger_now()

                try:
                    p = Path("temp_dc.pdf")
                    if p.exists():
                        p.unlink()
                except Exception:
                    pass
                needs_rerun = True

            elif msg == "__PROCESS_FAILED__" or msg.startswith("__PROCESS_FAILED__"):
                err_detail = msg[len("__PROCESS_FAILED__"):].strip() or "Mines portal automation failed."
                dc_id = st.session_state.active_pass_id
                veh_no = (st.session_state.extracted_dc or {}).get("vehicle_no", "")
                st.session_state.processing = False
                if st.session_state.autopilot:
                    st.session_state.autopilot = False
                if dc_id:
                    dq.mark_failed(dc_id, err_detail)
                _append_log(f"❌ Mines site error (DC #{dc_id or '?'} / {veh_no or '?'}): {err_detail}")
                _append_log("🛑 Portal returned to e-Trans (Approved Permits) and staying ready — process a new DC to continue.")
                st.session_state.popup_modal = {
                    "kind": "error",
                    "title": "Mines Site Error",
                    "message": err_detail,
                    "vehicle_no": veh_no,
                    "dc_id": dc_id,
                }
                st.session_state.active_pass_id = ""
                st.session_state.extracted_dc = None
                st.toast(f"❌ Error: {err_detail[:80]}", icon="❌")
                needs_rerun = True

            else:
                _append_log(msg)
                needs_rerun = True

    worker = st.session_state.worker
    if st.session_state.logging_in and (worker is None or not worker.is_alive()):
        last_err = next(
            (line for line in reversed(st.session_state.log_lines) if "❌" in line or "error" in line.lower() or "fail" in line.lower()),
            "Background browser worker stopped unexpectedly.",
        )
        st.session_state.logging_in = False
        st.session_state.otp_requested = False
        st.session_state.otp_submitted = False
        st.session_state.worker = None
        st.session_state.popup_modal = {
            "kind": "error",
            "title": "Mines Portal Login Error",
            "message": last_err,
            "vehicle_no": "",
            "dc_id": "",
        }
        needs_rerun = True

    if st.session_state.processing and (worker is None or not worker.is_alive()):
        last_err = next(
            (line for line in reversed(st.session_state.log_lines) if "❌" in line or "error" in line.lower() or "fail" in line.lower()),
            "Background browser worker stopped unexpectedly while processing.",
        )
        dc_id = st.session_state.active_pass_id
        veh_no = (st.session_state.extracted_dc or {}).get("vehicle_no", "")
        st.session_state.processing = False
        st.session_state.autopilot = False
        st.session_state.worker = None
        if dc_id:
            dq.mark_failed(dc_id, last_err)
        st.session_state.active_pass_id = ""
        st.session_state.extracted_dc = None
        st.session_state.popup_modal = {
            "kind": "error",
            "title": "Mines Site Error",
            "message": last_err,
            "vehicle_no": veh_no,
            "dc_id": dc_id,
        }
        needs_rerun = True

    if needs_rerun and rerun:
        st.rerun()
    return needs_rerun


def _load_driver_records() -> list:
    save_path = Path("uploaded_royalty.xlsx")
    if save_path.exists():
        recs, _ = load_records(str(save_path))
        return recs
    return []


def _parse_valid_distance(raw_val: str) -> Optional[str]:
    """Validates user-entered Distance in K.M. (positive integer or decimal)."""
    cleaned = str(raw_val or "").strip()
    if not cleaned:
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if val <= 0:
        return None
    return cleaned


def _dispatch_entry(
    dq: DispatchQueue,
    entry: dict,
    excel_records: list,
    distance_km: str,
    source_label: str = "Manual",
) -> bool:
    """Marks an entry as 'processing' in the FIFO queue and submits it to PlaywrightWorker."""
    if not st.session_state.worker or st.session_state.processing:
        return False

    dequeued = dq.dequeue_by_id(entry["dc_id"])
    if not dequeued:
        return False

    matched_driver = None
    if excel_records:
        matched_driver = excel_records[st.session_state.driver_row_index % len(excel_records)]

    mapped = map_smartquarry_record(dequeued["raw"], matched_driver, distance_km=distance_km)
    st.session_state.extracted_dc = mapped
    st.session_state.active_pass_id = dequeued["dc_id"]

    pdf_dir = Path(st.session_state.pdf_folder)
    pdf_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    filename = f"TP_{mapped['vehicle_no']}_{mapped['pass_no']}_{ts}.pdf"
    pdf_path = pdf_dir / filename

    st.session_state.popup_modal = None
    st.session_state.last_completed_info = ""
    st.session_state.processing = True
    st.session_state.worker.cmd_queue.put({
        "type": "PROCESS_VEHICLE",
        "data": mapped,
        "pdf_path": str(pdf_path),
    })
    _append_log(
        f"⚡ [{source_label}] Dequeued {mapped['vehicle_no']} | DC #{dequeued['dc_id']} | "
        f"Pass {mapped['pass_no']} | Dist {mapped['distance_km']} KM"
    )
    return True


def _render_queue_panel(
    plant_name: str,
    allow_process: bool,
    excel_records: list,
) -> None:
    """Renders the SmartQuarry FIFO DispatchQueue controls, metrics, and status tabs."""
    dq = get_dispatch_queue(plant_name)
    poller: SmartQuarryPoller = st.session_state.poller

    st.markdown(f'<div class="card"><div class="card-title">📋 SmartQuarry Live Queue (All Pending & Updated DCs) — {plant_name}</div>', unsafe_allow_html=True)

    # Sync Scope & Manual Controls
    ctrl_c1, ctrl_c2, ctrl_c3 = st.columns([2.2, 1.3, 1.3])
    with ctrl_c1:
        selected_scope = st.selectbox(
            "Pull Window",
            options=list(SYNC_SCOPE_OPTIONS.keys()),
            index=list(SYNC_SCOPE_OPTIONS.keys()).index(st.session_state.sync_scope),
            key="sync_scope_select",
        )
        if selected_scope != st.session_state.sync_scope:
            st.session_state.sync_scope = selected_scope
            if selected_scope == "All Today's Dispatches":
                dq.clear_seen_and_resync_window()
            poller.configure(
                plant_name=plant_name,
                max_age_hours=SYNC_SCOPE_OPTIONS[selected_scope],
            )
            st.rerun(scope="app")
    with ctrl_c2:
        st.markdown("<div style='height:26px'></div>", unsafe_allow_html=True)
        if st.button("🔄 Pull Updates", width="stretch", key=f"pull_now_{plant_name}"):
            if SYNC_SCOPE_OPTIONS[st.session_state.sync_scope] is None:
                dq.clear_seen_and_resync_window()
            res = dq.sync_from_smartquarry(max_age_hours=SYNC_SCOPE_OPTIONS[st.session_state.sync_scope])
            _append_log(
                f"🔄 [Manual Sync] {plant_name}: fetched={res['fetched']}, "
                f"+{res['enqueued']} new, ~{res['updated']} updated"
            )
            st.toast(f"Synced: +{res['enqueued']} new, ~{res['updated']} updated", icon="🔄")
            st.rerun(scope="app")
    with ctrl_c3:
        st.markdown("<div style='height:26px'></div>", unsafe_allow_html=True)
        if st.button("⏭️ Clear Backlog", width="stretch", key=f"skip_all_{plant_name}"):
            skipped_n = dq.skip_all_queued("Backlog cleared by operator")
            _append_log(f"⏭️ Cleared {skipped_n} queued item(s) for {plant_name}.")
            st.toast(f"Skipped {skipped_n} queued dispatch(es).", icon="⏭️")
            st.rerun(scope="app")

    stats = dq.stats()
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("⏳ Queued", stats["queued"])
    m2.metric("⚙️ Processing", stats["processing"])
    m3.metric("✅ Completed", stats["completed"])
    m4.metric("❌ Failed", stats["failed"])

    last_sync = stats.get("last_sync_at") or "Syncing..."
    last_stats = stats.get("last_sync_stats") or {}
    poller_err = f" | ⚠️ {poller.last_error}" if poller.last_error else ""
    st.caption(
        f"Last Pull: `{last_sync}` | Fetched: **{last_stats.get('fetched', 0)}** | "
        f"Aged/Seen: **{last_stats.get('ignored_aged', 0)}** | Invalid: **{last_stats.get('ignored_invalid', 0)}**{poller_err}"
    )

    queued_items = dq.get_queued()
    processing_items = dq.get_processing()
    completed_items = dq.get_completed(limit=20)
    failed_items = dq.get_failed(limit=20)
    skipped_items = dq.get_skipped(limit=50)

    dist_error_placeholder = None
    manual_dist_raw = ""
    if allow_process and not st.session_state.processing:
        manual_dist_raw = st.text_input(
            "📏 Distance in K.M.",
            value="",
            placeholder="Enter Distance in K.M. (e.g. 25)",
            key=f"distance_km_input_{st.session_state.distance_input_key}",
            help="Required for Consignee form 'Distance In K.M' (cleared automatically after PDF generation).",
        )
        dist_error_placeholder = st.empty()

    if st.session_state.processing:
        st.info(
            f"⚙️ Processing DC #{st.session_state.active_pass_id or '...'} — "
            "generating PDF and returning to e-Trans..."
        )
    elif allow_process and queued_items:
        head_entry = queued_items[0]
        head_raw = head_entry["raw"]
        if st.button(
            f"⚡ Process Top DC ({head_raw.get('VehicleNo')} — DC #{head_entry['dc_id']})",
            width="stretch",
            type="primary",
            key=f"proc_fifo_head_{head_entry['dc_id']}",
        ):
            valid_dist = _parse_valid_distance(manual_dist_raw)
            if not valid_dist:
                dist_error_placeholder.error("⚠️ Please enter a valid Distance in K.M. before processing.")
            elif _dispatch_entry(dq, head_entry, excel_records, distance_km=valid_dist, source_label="Queue Top"):
                st.rerun(scope="app")

    tab_q, tab_p, tab_c, tab_f = st.tabs([
        f"⏳ Queued ({len(queued_items)})",
        f"⚙️ Processing ({len(processing_items)})",
        f"✅ Completed ({stats['completed']})",
        f"❌ Failed / Skipped ({len(failed_items) + len(skipped_items)})",
    ])

    with tab_q:
        if queued_items:
            page_size = 25
            total_queued = len(queued_items)
            total_pages = max(1, (total_queued + page_size - 1) // page_size)
            cur_page = min(max(0, int(st.session_state.get("queue_page", 0))), total_pages - 1)
            st.session_state.queue_page = cur_page
            start_idx = cur_page * page_size
            end_idx = min(start_idx + page_size, total_queued)
            visible_queued = queued_items[start_idx:end_idx]

            st.caption(
                f"Showing **{start_idx + 1}–{end_idx}** of **{total_queued}** un-printed DC(s) (latest / updated on top). "
                "Click **▶ Process** on any DC to generate its PDF (stops at e-Trans after PDF):"
            )
            if total_queued > page_size:
                pg_c1, pg_c2, pg_c3 = st.columns([1.2, 2.6, 1.2])
                with pg_c1:
                    if st.button("◀ Prev", key=f"q_prev_{plant_name}", width="stretch", disabled=(cur_page <= 0)):
                        st.session_state.queue_page = max(0, cur_page - 1)
                        st.rerun(scope="app")
                with pg_c2:
                    st.caption(f"Page **{cur_page + 1}** / **{total_pages}**")
                with pg_c3:
                    if st.button("Next ▶", key=f"q_next_{plant_name}", width="stretch", disabled=(cur_page >= total_pages - 1)):
                        st.session_state.queue_page = min(total_pages - 1, cur_page + 1)
                        st.rerun(scope="app")

            list_box = st.container(height=420) if len(visible_queued) > 6 else st.container()
            with list_box:
                for idx, entry in enumerate(visible_queued, start=start_idx + 1):
                    raw = entry["raw"]
                    r1, r2, r3 = st.columns([3.0, 2.0, 2.0])
                    with r1:
                        badge = "🟢 NEXT " if idx == 1 else f"#{idx} "
                        upd_badge = " `🔄 UPDATED`" if int(entry.get("update_count") or 0) > 0 else ""
                        st.markdown(f"{badge}🚛 **`{raw.get('VehicleNo')}`** | DC #{entry['dc_id']}{upd_badge}")
                        st.caption(
                            f"🕒 **{raw.get('FormattedTime') or ''}** | "
                            f"{raw.get('PartyName')} ➔ {raw.get('LocationName')}"
                        )
                    with r2:
                        st.markdown(f"⚖️ **{raw.get('NetWeight')} MT** | {raw.get('Material')}")
                        pass_disp = raw.get("PassNo") if raw.get("PassNo") not in (None, "", "0") else entry["dc_id"]
                        st.caption(f"Pass: `{pass_disp}`")
                    with r3:
                        b1, b2 = st.columns([2.2, 1.0])
                        with b1:
                            if allow_process and not st.session_state.processing:
                                if st.button(
                                    "▶ Process",
                                    help="Process this DC & generate PDF (stops at e-Trans after PDF)",
                                    key=f"btn_p_{entry['dc_id']}",
                                    width="stretch",
                                ):
                                    valid_dist = _parse_valid_distance(manual_dist_raw)
                                    if not valid_dist:
                                        if dist_error_placeholder is not None:
                                            dist_error_placeholder.error("⚠️ Please enter a valid Distance in K.M. before processing.")
                                        st.toast("Enter Distance in K.M. first!", icon="⚠️")
                                    elif _dispatch_entry(dq, entry, excel_records, distance_km=valid_dist, source_label="Manual"):
                                        st.rerun(scope="app")
                        with b2:
                            if st.button("⏭️", help="Skip Dispatch", key=f"btn_skip_{entry['dc_id']}", width="stretch"):
                                dq.skip_item(entry["dc_id"])
                                st.rerun(scope="app")
                    st.markdown("<hr style='margin:4px 0;opacity:0.15'/>", unsafe_allow_html=True)
        else:
            st.success(f"✅ Queue is empty for **{plant_name}**. Waiting for next updated dispatch from SmartQuarry...")

    with tab_p:
        if processing_items:
            for entry in processing_items:
                raw = entry["raw"]
                st.info(
                    f"⚙️ **`{raw.get('VehicleNo')}`** | DC #{entry['dc_id']} | "
                    f"**{raw.get('NetWeight')} MT** ({raw.get('Material')}) — Attempt #{entry.get('attempts', 1)}"
                )
        else:
            st.caption("No dispatch currently being processed.")

    with tab_c:
        if completed_items:
            for entry in completed_items:
                raw = entry["raw"]
                st.markdown(
                    f"✅ **`{raw.get('VehicleNo')}`** | DC #{entry['dc_id']} | "
                    f"**{raw.get('NetWeight')} MT** {raw.get('Material')} | Done: `{entry.get('completed_at')}`"
                )
        else:
            st.caption("No completed dispatches recorded in queue yet.")

    with tab_f:
        if skipped_items:
            if st.button(
                f"🔁 Restore All Skipped to Queue ({len(skipped_items)})",
                key=f"restore_skipped_{plant_name}",
                width="stretch",
            ):
                restored = dq.restore_all_skipped()
                _append_log(f"🔁 Restored {restored} skipped DC(s) back to queue for {plant_name}.")
                st.toast(f"Restored {restored} skipped DC(s) to queue.", icon="🔁")
                st.rerun(scope="app")
        combined_err = failed_items + skipped_items
        if combined_err:
            for entry in combined_err:
                raw = entry["raw"]
                fc1, fc2 = st.columns([4, 1.2])
                with fc1:
                    icon = "❌" if entry["status"] == "failed" else "⏭️"
                    st.markdown(
                        f"{icon} **`{raw.get('VehicleNo')}`** | DC #{entry['dc_id']} "
                        f"({raw.get('NetWeight')} MT {raw.get('Material')})"
                    )
                    st.caption(f"Reason: {entry.get('last_error') or entry['status']} | At: `{entry.get('updated_at')}`")
                with fc2:
                    if st.button("🔁 Retry", key=f"retry_{entry['dc_id']}", width="stretch"):
                        dq.retry_item(entry["dc_id"])
                        st.rerun(scope="app")
                st.markdown("<hr style='margin:4px 0;opacity:0.15'/>", unsafe_allow_html=True)
        else:
            st.caption("No failed or skipped dispatches.")

    st.markdown('</div>', unsafe_allow_html=True)


def _clear_popup_modal() -> None:
    st.session_state.popup_modal = None


@st.dialog("✅ PDF Generated Successfully", width="small", dismissible=True, on_dismiss=_clear_popup_modal)
def _show_success_popup(modal_data: dict) -> None:
    st.success(modal_data.get("message") or "PDF generated successfully!")
    meta_parts = []
    if modal_data.get("vehicle_no"):
        meta_parts.append(f"**Vehicle:** `{modal_data['vehicle_no']}`")
    if modal_data.get("dc_id"):
        meta_parts.append(f"**DC #:** `{modal_data['dc_id']}`")
    if meta_parts:
        st.markdown(" | ".join(meta_parts))
    if modal_data.get("pdf_name"):
        st.caption(f"File: `{modal_data['pdf_name']}`")

    pdf_path_str = modal_data.get("pdf_path") or ""
    pdf_p = Path(pdf_path_str) if pdf_path_str else None
    if pdf_p and pdf_p.exists():
        with open(str(pdf_p), "rb") as f:
            pdf_bytes = f.read()
        st.download_button(
            label=f"⬇️ Download {pdf_p.name}",
            data=pdf_bytes,
            file_name=pdf_p.name,
            mime="application/pdf",
            width="stretch",
            key=f"popup_dl_{pdf_p.stem}",
        )

    if st.button("OK", type="primary", width="stretch", key="popup_ok_success"):
        st.session_state.popup_modal = None
        st.rerun()


@st.dialog("❌ Error Alert", width="small", dismissible=True, on_dismiss=_clear_popup_modal)
def _show_error_popup(modal_data: dict) -> None:
    st.error(modal_data.get("message") or "An error occurred on the Mines portal.")
    meta_parts = []
    if modal_data.get("vehicle_no"):
        meta_parts.append(f"**Vehicle:** `{modal_data['vehicle_no']}`")
    if modal_data.get("dc_id"):
        meta_parts.append(f"**DC #:** `{modal_data['dc_id']}`")
    if meta_parts:
        st.markdown(" | ".join(meta_parts))
    if modal_data.get("title") != "Mines Portal Login Error":
        st.info(
            "Mines portal has returned to **e-Trans (Approved Permits)** and is waiting. "
            "Process any new DC to continue automation."
        )
    if st.button("OK", type="primary", width="stretch", key="popup_ok_error"):
        st.session_state.popup_modal = None
        st.rerun()


def _render_active_popup() -> None:
    modal = st.session_state.get("popup_modal")
    if not isinstance(modal, dict):
        return
    if modal.get("kind") == "success":
        _show_success_popup(modal)
    elif modal.get("kind") == "error":
        _show_error_popup(modal)


drain_worker_logs()
_render_active_popup()

# Keep SmartQuarryPoller aligned with current plant and pull window
st.session_state.poller.configure(
    plant_name=st.session_state.current_plant,
    max_age_hours=SYNC_SCOPE_OPTIONS[st.session_state.sync_scope],
)

# ─────────────────────────────────────────────────────────────────────────────
#  Header Layout
# ─────────────────────────────────────────────────────────────────────────────

plant_display = st.session_state.current_plant if st.session_state.logged_in else "Plant Login"

st.markdown(f"""
<div class="hdr">
  <div>
    <div class="hdr-title">🚛 Transit Pass Automation — Telangana Mines</div>
    <div class="hdr-sub">Crusher Plant Weighbridge ➔ SmartQuarry Live Queue (Latest on Top) ➔ Govt E-Permit Direct Integration</div>
  </div>
  <div class="hdr-badge">🏭 {plant_display}</div>
</div>
""", unsafe_allow_html=True)

# Sidebar
st.sidebar.markdown(f"### 🏭 Plant: **{st.session_state.current_plant}**")
if st.session_state.logged_in:
    st.sidebar.markdown(f"**Username:** `{st.session_state.username}`")
    st.sidebar.markdown("**Mines Session:** `🟢 ACTIVE`")
    st.sidebar.markdown(f"**Auto-Pilot:** `{'🟢 ON' if st.session_state.autopilot else '⚪ OFF'}`")
    st.sidebar.markdown(f"**PDF Save Folder:** `{st.session_state.pdf_folder}`")

    if st.sidebar.button("🔒 Logout Plant Session", width="stretch"):
        if st.session_state.worker:
            st.session_state.worker.stop()
            st.session_state.worker = None
        st.session_state.logged_in = False
        st.session_state.logging_in = False
        st.session_state.otp_requested = False
        st.session_state.otp_submitted = False
        st.session_state.extracted_dc = None
        st.session_state.active_pass_id = ""
        st.session_state.last_completed_info = ""
        st.session_state.distance_km = ""
        st.session_state.distance_input_key += 1
        st.session_state.autopilot = False
        st.session_state.popup_modal = None
        st.session_state.queue_page = 0
        st.session_state.log_lines = []
        st.toast("Plant session terminated.")
        st.rerun()

# ─────────────────────────────────────────────────────────────────────────────
#  Two-Column Workspace
# ─────────────────────────────────────────────────────────────────────────────

col_l, col_r = st.columns([1.1, 0.9], gap="large")
excel_records = _load_driver_records()
active_dq = get_dispatch_queue(st.session_state.current_plant)

# Auto-Pilot Execution Trigger: Dequeue head of FIFO queue when idle
if st.session_state.logged_in and st.session_state.autopilot and not st.session_state.processing:
    next_entry = active_dq.peek_next()
    ap_dist = _parse_valid_distance(
        st.session_state.get(f"distance_km_input_{st.session_state.distance_input_key}", "")
    )
    if next_entry and ap_dist:
        if _dispatch_entry(active_dq, next_entry, excel_records, distance_km=ap_dist, source_label="Auto-Pilot"):
            st.toast(f"🤖 Auto-Pilot processing: {next_entry['raw'].get('VehicleNo')}", icon="⚡")
            st.rerun()

# ═══════════════════════════════════════
#  LEFT PANEL — Operations
# ═══════════════════════════════════════

with col_l:
    if not st.session_state.logged_in:
        # Phase 1: Login per Plant
        st.markdown('<div class="card"><div class="card-title">🔑 Step 1 — Select Crusher Plant & Login to Mines Portal</div>', unsafe_allow_html=True)

        sel_plant = st.selectbox(
            "Select Your Crusher Plant",
            options=KNOWN_CRUSHERS,
            index=KNOWN_CRUSHERS.index(st.session_state.current_plant) if st.session_state.current_plant in KNOWN_CRUSHERS else 0,
            key="login_plant_select",
        )
        if sel_plant != st.session_state.current_plant:
            st.session_state.current_plant = sel_plant
            st.session_state.queue_page = 0
            st.session_state.poller.configure(
                plant_name=sel_plant,
                max_age_hours=SYNC_SCOPE_OPTIONS[st.session_state.sync_scope],
            )
            st.rerun()

        if not st.session_state.logging_in:
            with st.form("plant_login_form", border=False):
                st.session_state.setdefault("login_username_input", st.session_state.username)
                st.session_state.setdefault("login_headless_toggle", st.session_state.headless)
                username = st.text_input(
                    f"Mines Portal Username for {sel_plant}",
                    placeholder="Enter Username",
                    key="login_username_input",
                )
                password = st.text_input(
                    "Password",
                    placeholder="Enter Password",
                    type="password",
                    key="login_password_input",
                )
                headless = st.toggle(
                    "🕶️ Headless Mode (Invisible Browser)",
                    key="login_headless_toggle",
                )
                login_clicked = st.form_submit_button(
                    f"🔑 Log In {sel_plant} Session",
                    width="stretch",
                    type="primary",
                )

            if login_clicked:
                username_clean = (username or "").strip()
                st.session_state.username = username_clean
                st.session_state.headless = bool(headless)
                if username_clean and password:
                    if st.session_state.worker:
                        try:
                            st.session_state.worker.stop()
                        except Exception:
                            pass
                        st.session_state.worker = None

                    st.session_state.logging_in = True
                    st.session_state.otp_requested = False
                    st.session_state.otp_submitted = False
                    st.session_state.popup_modal = None
                    st.session_state.log_lines = []

                    worker = PlaywrightWorker(headless=bool(headless))
                    worker.start()
                    st.session_state.worker = worker

                    worker.cmd_queue.put({
                        "type": "LOGIN",
                        "username": username_clean,
                        "password": password,
                    })
                    st.toast(f"Starting login for {sel_plant}...")
                    st.rerun()
                else:
                    st.error("Please enter both username and password.")
        else:
            st.info("🔄 Connecting and authenticating with Mines portal... Please wait.")

        if st.session_state.otp_requested and not st.session_state.otp_submitted:
            st.markdown(
                '<div class="otp-section">'
                '<div class="otp-label">📲 Enter Mines Portal OTP</div>'
                f'<div>Enter the verification OTP sent for {sel_plant}:</div>'
                '</div>',
                unsafe_allow_html=True,
            )
            with st.form("otp_submit_form", border=False):
                otp_val = st.text_input("OTP Code", max_chars=8, placeholder="Enter OTP here", key="otp_field")
                otp_submitted = st.form_submit_button("Submit OTP", width="stretch", type="primary")
            if otp_submitted:
                if otp_val.strip() and st.session_state.worker:
                    st.session_state.worker.otp_queue.put(otp_val.strip())
                    st.session_state.otp_submitted = True
                    st.toast("OTP submitted. Logging in...")
                    st.rerun()
                else:
                    st.error("Please enter the OTP.")
        st.markdown('</div>', unsafe_allow_html=True)

    else:
        current_plant = st.session_state.current_plant

        ap_class = "autopilot-box" if st.session_state.autopilot else "autopilot-idle"
        if st.session_state.autopilot:
            mode_title = "⚡ Continuous Auto-Pilot: 🟢 ACTIVE"
            mode_sub = (
                f"Automatically processing all queued & upcoming updated dispatches for <b>{current_plant}</b> without stopping."
            )
        else:
            mode_title = "🛑 Step-by-Step Mode: Stops at e-Trans After Each PDF"
            mode_sub = (
                f"All generated & updated DCs stay in the queue for <b>{current_plant}</b>. "
                "Click <b>▶ Process</b> on any DC to generate 1 PDF — automation will stop at <b>e-Trans</b> so you can start the next DC."
            )
        st.markdown(f"""
        <div class="{ap_class}">
          <div class="autopilot-title">{mode_title}</div>
          <div class="autopilot-sub">{mode_sub}</div>
        </div>
        """, unsafe_allow_html=True)

        if st.session_state.last_completed_info and not st.session_state.processing:
            st.success(f"✅ {st.session_state.last_completed_info}")

        st.session_state.autopilot = st.checkbox(
            "⚡ Enable Continuous Auto-Pilot (Auto-process all queued DCs without stopping)",
            value=st.session_state.autopilot,
        )

        _render_queue_panel(
            current_plant,
            allow_process=True,
            excel_records=excel_records,
        )

        if not st.session_state.processing and not st.session_state.autopilot:
            @st.fragment(run_every=2)
            def _live_queue_watcher():
                dq_w = get_dispatch_queue(current_plant)
                st_w = dq_w.stats()
                head_w = dq_w.peek_next()
                sig = (
                    f"{current_plant}|{st_w.get('queued')}|{st_w.get('processing')}|"
                    f"{st_w.get('completed')}|{st_w.get('failed')}|"
                    f"{head_w['dc_id'] if head_w else ''}|"
                    f"{head_w.get('fingerprint', '') if head_w else ''}"
                )
                changed = _drain_poller_logs()
                if not st.session_state.last_seen_queue_sig:
                    st.session_state.last_seen_queue_sig = sig
                elif sig != st.session_state.last_seen_queue_sig:
                    st.session_state.last_seen_queue_sig = sig
                    changed = True
                if changed:
                    st.rerun(scope="app")

            _live_queue_watcher()

        # Assigned Driver Section
        st.markdown(f'<div class="card"><div class="card-title">🚗 Driver Database — {current_plant}</div>', unsafe_allow_html=True)
        if excel_records:
            total_d = len(excel_records)
            cur_idx = st.session_state.driver_row_index % total_d
            cur_driver = excel_records[cur_idx]
            d_c1, d_c2 = st.columns([3, 1])
            with d_c1:
                st.info(
                    f"**Next Assigned Driver (Row #{cur_idx + 1} of {total_d}):**\n\n"
                    f"**Driver:** `{cur_driver.get('driver', 'N/A')}` | "
                    f"**License:** `{cur_driver.get('license', 'N/A')}` | "
                    f"**Mobile:** `{cur_driver.get('driver_mobile', 'N/A')}`"
                )
            with d_c2:
                if st.button("⏭️ Next Driver", width="stretch"):
                    st.session_state.driver_row_index += 1
                    st.rerun()
        st.markdown('</div>', unsafe_allow_html=True)

        # Emergency Backup Manual Upload Expander
        with st.expander("📁 Emergency / Manual DC PDF Upload"):
            st.caption("Use this only if SmartQuarry is offline:")
            dc_file = st.file_uploader(
                "Upload DC PDF",
                type=["pdf"],
                key=f"dc_pdf_{st.session_state.dc_uploader_key}",
                label_visibility="collapsed",
            )
            if dc_file and st.session_state.extracted_dc is None:
                temp_pdf = Path("temp_dc.pdf")
                temp_pdf.write_bytes(dc_file.read())
                from dc_processor import extract_dc_data
                st.session_state.extracted_dc = extract_dc_data(temp_pdf)
                st.toast("Extracted manual DC PDF!")
                st.rerun()

# ═══════════════════════════════════════
#  RIGHT PANEL — Queue Preview (pre-login), Saved Passes & Live Logs
# ═══════════════════════════════════════

with col_r:
    if not st.session_state.logged_in:
        # Show Live SmartQuarry Queue even before Mines portal login (auto-refreshes every 8s when not logging in)
        if st.session_state.logging_in:
            _render_queue_panel(st.session_state.current_plant, allow_process=False, excel_records=excel_records)
        else:
            @st.fragment(run_every=3)
            def _live_queue_preview():
                if _drain_poller_logs():
                    st.rerun(scope="app")
                _render_queue_panel(
                    st.session_state.current_plant,
                    allow_process=False,
                    excel_records=excel_records,
                )

            _live_queue_preview()

    # Generated Passes (Saved Locally)
    st.markdown(f'<div class="card"><div class="card-title">📄 {st.session_state.current_plant if st.session_state.logged_in else ""} Generated Passes (Saved Locally)</div>', unsafe_allow_html=True)
    st.caption(f"💾 Saving PDFs locally to: `{st.session_state.pdf_folder}`")

    if st.session_state.pdf_files:
        st.caption(f"Showing **{len(st.session_state.pdf_files)}** generated pass(es):")
        for pdf_path_str in reversed(st.session_state.pdf_files[-8:]):
            pdf_p = Path(pdf_path_str)
            if pdf_p.exists():
                with open(str(pdf_p), "rb") as f:
                    pdf_bytes = f.read()
                st.download_button(
                    label=f"⬇️ {pdf_p.stem}",
                    data=pdf_bytes,
                    file_name=pdf_p.name,
                    mime="application/pdf",
                    width="stretch",
                    key=f"pdf_dl_{pdf_p.stem}",
                )
                st.markdown("<hr style='margin:4px 0;opacity:0.15'/>", unsafe_allow_html=True)
    else:
        st.info("No transit passes generated yet in this session.")
    st.markdown('</div>', unsafe_allow_html=True)

    # Live Automation Log
    st.markdown('<div class="card"><div class="card-title">📋 Live Automation & Queue Log</div>', unsafe_allow_html=True)

    def _cls(line: str) -> str:
        l = line.lower()
        if "✅" in line or "success" in l or "saved" in l:
            return "ok"
        if "❌" in line or "error" in l or "fail" in l:
            return "err"
        if "⚠️" in line or "warn" in l:
            return "warn"
        return "info"

    log_html = "\n".join(
        f'<div class="{_cls(l)}">{l}</div>'
        for l in st.session_state.log_lines[-250:]
    ) or '<div style="color:#475569">Waiting for connection...</div>'

    st.markdown(f'<div class="log-box">{log_html}</div>', unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)

# ─────────────────────────────────────────────────────────────────────────────
#  Auto-Refresh Polling Loop
# ─────────────────────────────────────────────────────────────────────────────

if st.session_state.logging_in or st.session_state.processing or (st.session_state.logged_in and st.session_state.autopilot):
    @st.fragment(run_every=1.5)
    def _worker_status_watcher() -> None:
        if drain_worker_logs(rerun=False):
            st.rerun(scope="app")
        if st.session_state.logged_in and st.session_state.autopilot and not st.session_state.processing:
            dq_ap = get_dispatch_queue(st.session_state.current_plant)
            ap_dist = _parse_valid_distance(
                st.session_state.get(f"distance_km_input_{st.session_state.distance_input_key}", "")
            )
            if dq_ap.peek_next() and ap_dist:
                st.rerun(scope="app")

    _worker_status_watcher()
