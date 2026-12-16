"""
dc_processor.py — Extracts structured fields from Delivery Challan (DC) PDFs.
Uses the pypdf library.
"""
from __future__ import annotations
import re
from pathlib import Path
import pypdf

def clean_vehicle_no(veh: str) -> str:
    """Normalize vehicle plate number by removing spaces, hyphens and uppercasing."""
    if not veh:
        return ""
    return re.sub(r'[\s\-]', '', str(veh)).upper()

def extract_dc_data(pdf_path: str | Path) -> dict[str, str]:
    """
    Extracts key fields from a DC PDF.
    Returns:
        dict: {
            "product_name": "",
            "customer_name": "",
            "destination": "",
            "vehicle_no": "",
            "pass_no": "",
            "net_wt": ""
        }
    """
    data = {
        "product_name": "",
        "customer_name": "",
        "destination": "",
        "vehicle_no": "",
        "pass_no": "",
        "net_wt": ""
    }

    try:
        reader = pypdf.PdfReader(str(pdf_path))
        text = ""
        for page in reader.pages:
            text += page.extract_text() or ""

        # Normalize lines
        lines = [line.strip() for line in text.split('\n') if line.strip()]
        
        # 1. Vehicle No
        # Look for standard Indian registration format (e.g. TS08UA1234, AP28T5678)
        text_upper = text.upper()
        # Clean text from spaces and hyphens for regex search
        cleaned_text = re.sub(r'[\s\-]', '', text_upper)
        veh_match = re.search(r'\b([A-Z]{2}[0-9]{2}[A-Z]{1,3}[0-9]{4})\b', cleaned_text)
        if veh_match:
            data["vehicle_no"] = clean_vehicle_no(veh_match.group(1))
        else:
            # Fallback line search
            for line in lines:
                line_up = line.upper()
                if any(kw in line_up for kw in ["VEHICLE", "VEH.", "TRUCK", "LORRY"]):
                    m = re.search(r'([A-Z]{2}[ -]?[0-9]{2}[ -]?[A-Z]{1,3}[ -]?[0-9]{4})', line_up)
                    if m:
                        data["vehicle_no"] = clean_vehicle_no(m.group(1))
                        break

        # 2. Net Weight (Quantity)
        # Specifically target Net Wt / Net Weight / Net Quantity first
        net_wt_found = False
        for line in lines:
            m = re.search(r'net\s*(?:wt\.?|weight|qty|quantity)?\s*[:\-\s]\s*([0-9,]+(?:\.[0-9]+)?)', line, re.IGNORECASE)
            if m:
                raw_num = m.group(1).replace(',', '').strip()
                if raw_num:
                    data["net_wt"] = raw_num
                    net_wt_found = True
                    break

        if not net_wt_found:
            # Fallback search across lines
            weight_kws = ["net wt", "net weight", "net quantity", "net qty", "weight", "net", "tonnage", "quantity", "qty"]
            for line in lines:
                line_low = line.lower()
                if any(kw in line_low for kw in weight_kws):
                    # Remove commas inside numbers (e.g. 29,070 -> 29070)
                    cleaned_line = re.sub(r'(\d+),(\d+)', r'\1\2', line_low)
                    nums = re.findall(r'\b\d+(?:\.\d+)?\b', cleaned_line)
                    if nums:
                        data["net_wt"] = nums[-1] if len(nums) > 1 and "net" in line_low else nums[0]
                        break

        # 3. Pass No / Challan No
        pass_kws = ["pass no", "pass number", "gate pass", "challan no", "dc no", "delivery challan no", "invoice no", "gp no"]
        for line in lines:
            line_low = line.lower()
            if any(kw in line_low for kw in pass_kws):
                m = re.search(r'(?:pass\s*no|challan\s*no|dc\s*no|invoice\s*no|gp\s*no|number|gate\s*pass)\s*[:\-\s]\s*(\w+)', line_low)
                if m:
                    data["pass_no"] = m.group(1).upper()
                    break
                else:
                    parts = re.split(r'[:\-\s]+', line)
                    if len(parts) > 1:
                        data["pass_no"] = parts[-1].strip().upper()
                        break

        # 4. Product Name / Material
        product_kws = ["product name", "product", "material", "commodity", "item description", "description"]
        for line in lines:
            line_low = line.lower()
            if any(kw in line_low for kw in product_kws) and ":" in line:
                data["product_name"] = line.split(":", 1)[1].strip()
                break
            elif any(kw in line_low for kw in product_kws) and "-" in line:
                data["product_name"] = line.split("-", 1)[1].strip()
                break

        if data["product_name"]:
            # Normalize M-Sand to M Sand (case-insensitive)
            prod = data["product_name"]
            prod = re.sub(r'm\-sand', 'M Sand', prod, flags=re.IGNORECASE)
            # Normalize MM/Mm/mM to mm (e.g., 10MM -> 10mm)
            prod = re.sub(r'(\d+)\s*MM', r'\1mm', prod, flags=re.IGNORECASE)
            prod = prod.replace("MM", "mm").replace("Mm", "mm").replace("mM", "mm")
            data["product_name"] = prod.strip()

        # 5. Customer Name / Consignee
        cust_kws = ["customer name", "customer", "consignee", "billed to", "buyer", "m/s"]
        for line in lines:
            line_low = line.lower()
            matched_kw = next((kw for kw in cust_kws if kw in line_low), None)
            if matched_kw:
                if ":" in line:
                    data["customer_name"] = line.split(":", 1)[1].strip()
                elif "-" in line:
                    data["customer_name"] = line.split("-", 1)[1].strip()
                else:
                    data["customer_name"] = line.replace(matched_kw, "").strip()
                break

        # 6. Destination / Place of delivery
        dest_kws = ["destination", "delivery place", "place of delivery", "ship to", "unloading point", "destination point"]
        for line in lines:
            line_low = line.lower()
            matched_kw = next((kw for kw in dest_kws if kw in line_low), None)
            if matched_kw:
                if ":" in line:
                    data["destination"] = line.split(":", 1)[1].strip()
                elif "-" in line:
                    data["destination"] = line.split("-", 1)[1].strip()
                else:
                    data["destination"] = line.replace(matched_kw, "").strip()
                break

    except Exception as e:
        print(f"[DC Parser Error] {e}")

    return data
