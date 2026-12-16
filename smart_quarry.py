"""
smart_quarry.py — SmartQuarry Live Dispatch API Client & Normalizer
Connects directly to SmartQuarry (http://103.212.120.175:8010)
Logs in automatically using credentials and fetches real-time dispatch data.
Sorts by DispatchDate descending (Latest DC First).
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
import urllib.parse
import http.cookiejar
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, List, Dict, Set, Tuple

SMARTQUARRY_BASE_URL = "http://103.212.120.175:8010"
SQ_USERNAME = "RAMESH"
SQ_PASSWORD = "Ramesh@123"

# Crusher Plant ID mapping discovered directly from live SmartQuarry database
CRUSHER_ID_MAP = {
    "Bandamadaram":     "1001",
    "Bandamadaram IJM": "1003",
    "Sultanpur":        "1005",
    "BandamadaramRobo": "1014",
    "Madaram":          "1016",
    "Siddapur":         "1018",
    "SultanpurApthi":   "1020",
    "Propel":           "1022",
    "Mamidipalli":      "1024",
    "Kanapur":          "1026",
    "Tapang":           "1028",
    "Kazipally":        "1029",
    "Nagpur1":          "1033",
}

KNOWN_CRUSHERS = list(CRUSHER_ID_MAP.keys())

PROCESSED_DCS_DIR = Path("processed_dcs")
PROCESSED_DCS_DIR.mkdir(parents=True, exist_ok=True)

def parse_date_ms(d_str) -> int:
    """Extracts numeric millisecond timestamp from /Date(1793111280000)/ or numeric ID."""
    if not d_str:
        return 0
    m = re.search(r'\d+', str(d_str))
    return int(m.group(0)) if m else 0

def format_json_date(d_str) -> str:
    """Formats /Date(1793111280000)/ to 'YYYY-MM-DD HH:MM' or 'HH:MM'."""
    ms = parse_date_ms(d_str)
    if not ms or ms < 1000000000000:
        return str(d_str or "")
    try:
        dt = datetime.fromtimestamp(ms / 1000.0)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(d_str or "")

class SmartQuarryClient:
    """Manages persistent session and API requests to SmartQuarry server."""
    _instance = None

    def __init__(self, username: str = SQ_USERNAME, password: str = SQ_PASSWORD):
        self.username = username
        self.password = password
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.logged_in = False

    @classmethod
    def get_instance(cls) -> SmartQuarryClient:
        if cls._instance is None:
            cls._instance = SmartQuarryClient()
        return cls._instance

    def login(self) -> bool:
        """Logs into SmartQuarry with verification token and session cookies."""
        try:
            req = urllib.request.Request(
                SMARTQUARRY_BASE_URL,
                headers={"User-Agent": "Mozilla/5.0"}
            )
            with self.opener.open(req, timeout=8) as resp:
                html = resp.read().decode("utf-8", errors="ignore")

            m = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', html)
            token = m.group(1) if m else ""

            login_data = urllib.parse.urlencode({
                "UserName": self.username,
                "Password": self.password,
                "__RequestVerificationToken": token
            }).encode("utf-8")

            post_req = urllib.request.Request(
                f"{SMARTQUARRY_BASE_URL}/",
                data=login_data,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": SMARTQUARRY_BASE_URL
                }
            )
            with self.opener.open(post_req, timeout=10) as resp:
                curr_url = resp.geturl()
                self.logged_in = "Dashboard" in curr_url or any(c.name == "Rocksand" for c in self.cj)
                return self.logged_in
        except Exception as e:
            print(f"[SmartQuarry Login Error]: {e}")
            self.logged_in = False
            return False

    def refresh_crushers(self) -> Dict[str, str]:
        """Fetches the latest CrusherId options from SmartQuarry /DispatchInfo/Index."""
        if not self.logged_in and not self.login():
            return dict(CRUSHER_ID_MAP)
        try:
            with self.opener.open(f"{SMARTQUARRY_BASE_URL}/DispatchInfo/Index", timeout=10) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
            matches = re.findall(r'<option[^>]*value=["\'](\d+)["\'][^>]*>(.*?)</option>', html, re.S)
            discovered = {}
            for cid, label in matches:
                name = re.sub(r'\s+', ' ', label).strip()
                if name and cid:
                    discovered[name] = cid.strip()
            if discovered:
                CRUSHER_ID_MAP.update(discovered)
                KNOWN_CRUSHERS[:] = list(CRUSHER_ID_MAP.keys())
        except Exception as e:
            print(f"[SmartQuarry Crusher Refresh Warning]: {e}")
        return dict(CRUSHER_ID_MAP)

    def fetch_dispatches(self, crusher_name: Optional[str] = None, date_str: Optional[str] = None) -> List[Dict]:
        """
        Calls /DispatchInfo/GetDispatchData to fetch live dispatches.
        Sorts results by DispatchDate descending (Newest / Latest First).
        """
        if not self.logged_in:
            ok = self.login()
            if not ok:
                return []

        if not date_str:
            now = datetime.now()
            today = now.strftime("%d/%m/%Y")
            if now.hour < 2:
                yesterday = (now - timedelta(days=1)).strftime("%d/%m/%Y")
                date_range = f"{yesterday} - {today}"
            else:
                date_range = f"{today} - {today}"
        else:
            date_range = date_str

        api_url = f"{SMARTQUARRY_BASE_URL}/DispatchInfo/GetDispatchData"

        params = []
        if crusher_name and crusher_name in CRUSHER_ID_MAP:
            params.append(("crusherid", CRUSHER_ID_MAP[crusher_name]))
        else:
            # Pass all crushers
            for cid in CRUSHER_ID_MAP.values():
                params.append(("crusherid", cid))

        params.append(("reportdate", date_range))
        payload = urllib.parse.urlencode(params).encode("utf-8")

        req = urllib.request.Request(
            api_url,
            data=payload,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{SMARTQUARRY_BASE_URL}/DispatchInfo/Index"
            }
        )

        for attempt in range(2):
            try:
                with self.opener.open(req, timeout=8) as resp:
                    raw_body = resp.read().decode("utf-8", errors="replace")
                    if raw_body.lstrip().startswith("<"):
                        # ASP.NET session expired and redirected to HTML login page
                        if attempt == 0 and self.login():
                            continue
                        return []

                    data = json.loads(raw_body)
                    items = data.get("data", [])

                    # If filtered by crusher, ensure CrusherName matches
                    if crusher_name and crusher_name != "All Plants":
                        items = [r for r in items if r.get("CrusherName", "").lower() == crusher_name.lower()]

                    # Add formatted time and event timestamp
                    for r in items:
                        r["FormattedTime"] = format_json_date(
                            r.get("GrossDate") or r.get("CreatedDate") or r.get("TareDate")
                        )

                    # Sort by latest dispatch/update timestamp DESCENDING (Latest first)
                    items = sorted(
                        items,
                        key=lambda x: (
                            get_record_timestamp_ms(x),
                            int(x.get("Id") or 0),
                        ),
                        reverse=True
                    )

                    return items
            except urllib.error.HTTPError as he:
                if he.code in (401, 403, 500) and attempt == 0:
                    self.login()
                    continue
                return []
            except json.JSONDecodeError:
                if attempt == 0 and self.login():
                    continue
                return []
            except Exception as e:
                print(f"[SmartQuarry Fetch Error]: {e}")
                return []
        return []

def normalize_material(mat_raw: str) -> str:
    """Normalize quarry material name to Mines Portal dropdown standard."""
    if not mat_raw:
        return "Road Metal"
    m = mat_raw.strip()
    if re.search(r'm[\s\-_]?sand', m, re.IGNORECASE):
        return "M Sand"
    m = re.sub(r'(\d+)\s*MM', r'\1mm', m, flags=re.IGNORECASE)
    return m

def map_smartquarry_record(
    item: dict,
    driver_record: Optional[dict] = None,
    distance_km: Optional[str] = None,
) -> dict:
    """
    Maps a raw SmartQuarry dispatch row into the exact schema required
    by automation.py's process_consignee_vehicle flow.
    """
    veh_raw = str(item.get("VehicleNo", item.get("vehicle_no", "")))
    clean_veh = re.sub(r'[\s\-]', '', veh_raw).upper()

    mat_raw = str(item.get("Material", item.get("material", "")))
    product_name = normalize_material(mat_raw)

    net_wt = str(item.get("NetWeight", item.get("net_weight", ""))).strip().replace(",", "")
    try:
        wt_val = float(net_wt)
        if wt_val > 500:
            net_wt = f"{wt_val / 1000.0:.3f}"
        else:
            net_wt = f"{wt_val:.3f}"
    except ValueError:
        pass

    raw_pass = str(item.get("PassNo") or "").strip()
    dc_id = str(item.get("Id") or "").strip()
    pass_no = raw_pass if raw_pass and raw_pass != "0" else dc_id
    cust_name = str(item.get("PartyName", item.get("customer_name", ""))).strip()
    dest = str(item.get("LocationName", item.get("destination", ""))).strip()
    crusher = str(item.get("CrusherName", item.get("crusher_name", ""))).strip()

    driver_name = ""
    driver_license = ""
    driver_mobile = ""

    if driver_record:
        driver_name = driver_record.get("driver", "")
        driver_license = driver_record.get("license", "")
        driver_mobile = driver_record.get("driver_mobile", driver_record.get("consignee_mobile", ""))

    return {
        "vehicle_no":       clean_veh,
        "customer_name":    cust_name,
        "product_name":     product_name,    # Maps to Aggregaters on Mines portal
        "destination":      dest,            # Maps to Dispatch Destination
        "net_wt":           net_wt,          # Dispatch Quantity in MT
        "pass_no":          pass_no,         # Stationary No. (DC Pass No.)
        "dc_id":            str(item.get("Id", "")),
        "crusher_name":     crusher,         # Plant identification
        "driver":           driver_name,
        "license":          driver_license,
        "driver_mobile":    driver_mobile,
        "consignee_mobile": driver_mobile,
        "sales_value":      "6500",          # Fixed at 6500 per user rule
        "distance_km":      str(distance_km).strip() if distance_km is not None else "",
    }

def get_processed_file(plant_name: str, storage_dir: Path | str = PROCESSED_DCS_DIR) -> Path:
    safe_name = re.sub(r'[^\w\-]', '_', plant_name)
    d = Path(storage_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"processed_{safe_name}.json"

def load_processed_ids(plant_name: str, storage_dir: Path | str = PROCESSED_DCS_DIR) -> Set[str]:
    p = get_processed_file(plant_name, storage_dir=storage_dir)
    if p.exists():
        try:
            return set(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            return set()
    return set()

def mark_dc_processed(plant_name: str, dc_id: str, storage_dir: Path | str = PROCESSED_DCS_DIR):
    p = get_processed_file(plant_name, storage_dir=storage_dir)
    s = load_processed_ids(plant_name, storage_dir=storage_dir)
    s.add(str(dc_id))
    p.write_text(json.dumps(list(s), indent=2), encoding="utf-8")

def fetch_live_smartquarry_dispatches(crusher_name: Optional[str] = None) -> List[Dict]:
    """Fetches real-time dispatches via SmartQuarryClient sorted newest first."""
    client = SmartQuarryClient.get_instance()
    items = client.fetch_dispatches(crusher_name)
    return items

def get_record_timestamp_ms(item: dict) -> int:
    """Returns latest millisecond timestamp across GrossDate/CreatedDate/TareDate for sorting/filtering."""
    return max(
        parse_date_ms(item.get("GrossDate")),
        parse_date_ms(item.get("CreatedDate")),
        parse_date_ms(item.get("TareDate")),
    )


def is_valid_dispatch(item: dict) -> Tuple[bool, str]:
    """Validates whether a SmartQuarry dispatch row is ready and eligible for E-Permit processing."""
    dc_id = str(item.get("Id") or "").strip()
    if not dc_id:
        return False, "Missing dispatch Id"

    party = str(item.get("PartyName") or "").strip().upper()
    if "CANCEL CUSTOMER" in party or party.startswith("CANCEL"):
        return False, f"Cancelled customer ({item.get('PartyName')})"

    veh = re.sub(r'[\s\-]', '', str(item.get("VehicleNo") or "")).upper()
    if not veh:
        return False, "Missing vehicle number"

    try:
        net_wt = float(str(item.get("NetWeight") or 0).replace(",", "").strip())
    except ValueError:
        net_wt = 0.0
    if net_wt <= 0:
        return False, f"Non-positive net weight ({net_wt})"

    return True, ""


def compute_record_fingerprint(item: dict) -> str:
    """Computes a stable hash of mutable dispatch fields to detect updates on SmartQuarry."""
    canonical = {
        "Id": str(item.get("Id") or "").strip(),
        "VehicleNo": str(item.get("VehicleNo") or "").strip().upper(),
        "Material": str(item.get("Material") or "").strip(),
        "NetWeight": str(item.get("NetWeight") or "").strip(),
        "GrossWeight": str(item.get("GrossWeight") or "").strip(),
        "TareWeight": str(item.get("TareWeight") or "").strip(),
        "PassNo": str(item.get("PassNo") or "").strip(),
        "PartyName": str(item.get("PartyName") or "").strip(),
        "LocationName": str(item.get("LocationName") or "").strip(),
        "CrusherName": str(item.get("CrusherName") or "").strip(),
        "TransporterName": str(item.get("TransporterName") or "").strip(),
        "TareDate": str(item.get("TareDate") or "").strip(),
        "CreatedDate": str(item.get("CreatedDate") or "").strip(),
        "GrossDate": str(item.get("GrossDate") or "").strip(),
        "TripStatus": str(item.get("TripStatus") or "").strip(),
    }
    blob = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def get_pending_dispatches_for_plant(plant_name: str) -> List[Dict]:
    """Returns valid dispatches for the specified plant that have not yet had a royalty pass generated, newest first."""
    processed = load_processed_ids(plant_name)
    all_for_plant = fetch_live_smartquarry_dispatches(plant_name)
    pending = []
    for r in all_for_plant:
        dc_id = str(r.get("Id", "")).strip()
        pass_no = str(r.get("PassNo", "")).strip()
        if dc_id in processed:
            continue
        if pass_no and pass_no != "0" and pass_no in processed:
            continue
        valid, _ = is_valid_dispatch(r)
        if valid:
            pending.append(r)
    return pending
