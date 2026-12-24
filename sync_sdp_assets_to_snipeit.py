import json
import os
import sys
import time
from pathlib import Path
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def load_env(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(Path(__file__).resolve().parent / ".env")

SDP_BASE_URL = os.getenv("SDP_BASE_URL", "")
SDP_AUTHTOKEN = os.getenv("SDP_AUTHTOKEN", "")

SNIPEIT_BASE_URL = os.getenv("SNIPEIT_BASE_URL", "")
SNIPEIT_TOKEN = os.getenv("SNIPEIT_TOKEN", "")

# Chế độ chạy thử:
#   True  = Chỉ đọc dữ liệu từ SDP và in ra màn hình để kiểm tra (an toàn)
#   False = Đẩy dữ liệu thật sang Snipe-IT
DRY_RUN = True

# Cấu hình lọc chi nhánh và phân trang
TARGET_SITE = "FVD"
SDP_PAGE_SIZE = 100

# ID mặc định / ánh xạ trên Snipe-IT (dùng khi không tìm thấy động)
DEFAULT_STATUS_ID = 2       # Ready to Deploy
DEFAULT_MODEL_ID = 1
DEFAULT_CATEGORY_ID = 2     # Workstations
DEFAULT_COMPANY_ID = 4      # FVD (id=4 có 3 asset; id=5 bị trùng tên FVD)

# Ánh xạ tên site -> company_id trên Snipe-IT (tránh nhầm khi trùng tên FVD id=4/5)
SITE_COMPANY_ID_MAP = {
    "FVD": 4,
    "FVQ": 1,
}

# Ánh xạ trạng thái SDP (state.name lowercase) -> tên Status Label trên Snipe-IT
STATUS_NAME_MAP = {
    "in use": "ready to deploy",
    "in store": "in store",
}

# Ánh xạ product_type.name bên SDP (lowercase) -> tên Category trên Snipe-IT
PRODUCT_TYPE_CATEGORY_MAP = {
    "workstation": "workstations",
    "printer": "printer",
    "scanner": "scanner",
    "mouse": "peripherals",
    "switch": "network device",
    "router": "network device",
    "server": "server",
    "tablet": "tablet",
    "laptop": "laptop",
    "desktop": "desktop",
}

SDP_HEADERS = {
    "TECHNICIAN_KEY": SDP_AUTHTOKEN,
    "Accept": "application/vnd.manageengine.sdp.v3+json",
}

SNIPEIT_HEADERS = {
    "Authorization": f"Bearer {SNIPEIT_TOKEN}",
    "Accept": "application/json",
    "Content-Type": "application/json",
}


def validate_tokens() -> bool:
    invalid = []
    if not SDP_AUTHTOKEN or SDP_AUTHTOKEN.startswith("DIEN_"):
        invalid.append("SDP_AUTHTOKEN")
    if not SNIPEIT_TOKEN or SNIPEIT_TOKEN.startswith("DIEN_"):
        invalid.append("SNIPEIT_TOKEN")
    if invalid:
        print(f"[CONFIG ERROR] Chưa điền token hợp lệ cho: {', '.join(invalid)}")
        return False
    return True


def safe_json(response: requests.Response) -> dict:
    try:
        data = response.json()
        return data if isinstance(data, dict) else {"data": data}
    except ValueError:
        return {"raw": response.text[:500]}


def extract_site_name(asset: dict) -> str:
    """Lấy tên site từ cấu trúc JSON của SDP v3."""
    site = asset.get("site")
    if isinstance(site, dict):
        return (site.get("name") or "").strip()
    if isinstance(site, str):
        return site.strip()
    return (asset.get("site_name") or "").strip()


def extract_nested_name(asset: dict, key: str) -> str:
    """Lấy trường name từ object lồng nhau (state, department, product_type, product...)."""
    val = asset.get(key)
    if isinstance(val, dict):
        return _clean_str(val.get("name"))
    return _clean_str(val)


def extract_model_info(asset: dict) -> tuple[str, str, str]:
    """Trả về (model_name, manufacturer_name, product_type_name)."""
    cs = asset.get("computer_system") if isinstance(asset.get("computer_system"), dict) else {}
    prod = asset.get("product") if isinstance(asset.get("product"), dict) else {}

    model_name = _clean_str(cs.get("model")) or _clean_str(prod.get("name"))
    manufacturer_raw = cs.get("system_manufacturer") or prod.get("manufacturer")
    manufacturer_name = (
        _clean_str(manufacturer_raw.get("name"))
        if isinstance(manufacturer_raw, dict)
        else _clean_str(manufacturer_raw)
    )
    product_type = extract_nested_name(asset, "product_type")
    return model_name, manufacturer_name, product_type


def build_notes(asset: dict, site: str, dept: str, state: str, product_type: str) -> str:
    """Tạo ghi chú chuẩn có gắn [SDP_ID:{id}] và thông tin cơ bản từ SDP."""
    lines: list[str] = []
    asset_id = asset.get("id")
    if asset_id is not None:
        lines.append(f"[SDP_ID:{asset_id}]")
    if product_type:
        lines.append(f"Type: {product_type}")
    if state:
        lines.append(f"SDP State: {state}")
    if site or dept:
        lines.append(f"Site/Dept: {' - '.join(x for x in (site, dept) if x)}")

    os_info = asset.get("operating_system")
    os_name = _clean_str(os_info.get("os") if isinstance(os_info, dict) else os_info)
    if os_name:
        lines.append(f"OS: {os_name}")

    ips = asset.get("ip_addresses")
    if isinstance(ips, list) and ips:
        ip_strs = [
            _clean_str(ip.get("ip_address") if isinstance(ip, dict) else ip)
            for ip in ips
        ]
        ip_strs = [ip for ip in ip_strs if ip]
        if ip_strs:
            lines.append(f"IP: {', '.join(ip_strs)}")

    user = asset.get("user")
    if isinstance(user, dict):
        u_name = _clean_str(user.get("name"))
        u_email = _clean_str(user.get("email_id"))
        if u_name or u_email:
            lines.append(f"SDP User: {u_name} ({u_email})" if u_name and u_email else f"SDP User: {u_name or u_email}")

    return "\n".join(lines)


def _clean_str(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_serial(value) -> str:
    s = _clean_str(value)
    return "" if s in ("-", "N/A", "n/a", "None", "null") else s


def extract_asset_serial(asset: dict) -> str:
    """Cho /api/v3/assets (Printer, Switch, Router, AP...): org -> discovered."""
    return (
        _clean_serial(asset.get("org_serial_number"))
        or _clean_serial(asset.get("discovered_serial_number"))
    )


def extract_workstation_serial(ws: dict) -> str:
    """Cho /api/v3/workstations (Laptop, Desktop, Tablet, Others)."""
    org_serial = _clean_serial(ws.get("org_serial_number"))
    cs = ws.get("computer_system") if isinstance(ws.get("computer_system"), dict) else {}
    service_tag = _clean_serial(cs.get("service_tag"))

    os_info = ws.get("operating_system")
    os_name = _clean_str(os_info.get("os") if isinstance(os_info, dict) else os_info).lower()
    model = _clean_str(cs.get("model")).lower()

    if "ipad" in model or "ios" in os_name:
        return org_serial

    if "macbook" in model or "mac" in os_name:
        return org_serial or service_tag

    return service_tag or org_serial


def extract_serial(asset: dict) -> str:
    """Chọn đúng rule lấy Serial theo nguồn endpoint (/workstations hay /assets)."""
    if asset.get("_sdp_source") == "workstations":
        return extract_workstation_serial(asset)
    return extract_asset_serial(asset)


def fetch_sdp_page(
    session: requests.Session,
    endpoint: str,
    start_index: int,
    row_count: int = SDP_PAGE_SIZE,
) -> tuple[list[dict], bool]:
    """Đọc 1 trang từ SDP endpoint, trả về (danh_sách_bản_ghi, has_more_rows)."""
    url = f"{SDP_BASE_URL}/{endpoint}"
    params = {
        "input_data": json.dumps({
            "list_info": {
                "row_count": row_count,
                "start_index": start_index,
            }
        })
    }
    response = session.get(
        url,
        headers=SDP_HEADERS,
        params=params,
        verify=False,
        timeout=30,
    )
    response.raise_for_status()
    data = safe_json(response)
    items = data.get(endpoint, [])
    has_more = bool(data.get("list_info", {}).get("has_more_rows", False))
    return items, has_more


def get_all_sdp_records(
    session: requests.Session,
    endpoint: str,
    row_count: int = SDP_PAGE_SIZE,
) -> list[dict]:
    """Lặp qua các trang để lấy toàn bộ bản ghi từ /assets hoặc /workstations."""
    all_items: list[dict] = []
    start_index = 1
    page = 1

    while True:
        try:
            items, has_more = fetch_sdp_page(session, endpoint, start_index, row_count)
        except Exception as e:
            print(f"[SDP ERROR] Lỗi khi đọc /{endpoint} trang {page}: {e}")
            break

        print(
            f"[SDP/{endpoint}] Trang {page} (start_index={start_index}): "
            f"đọc {len(items)} bản ghi | has_more_rows={has_more}"
        )
        for item in items:
            item["_sdp_source"] = endpoint
        all_items.extend(items)

        if not items or not has_more:
            break

        start_index += row_count
        page += 1

    return all_items


def merge_assets_and_workstations(
    assets: list[dict],
    workstations: list[dict],
) -> list[dict]:
    """Gộp /assets và /workstations theo id; ưu tiên bản ghi /workstations nếu trùng id."""
    ws_by_id = {str(ws.get("id")): ws for ws in workstations if ws.get("id") is not None}
    merged: list[dict] = []
    seen_ids: set[str] = set()

    for asset in assets:
        aid = asset.get("id")
        key = str(aid) if aid is not None else None
        if key and key in ws_by_id:
            merged.append(ws_by_id[key])
            seen_ids.add(key)
        else:
            merged.append(asset)
            if key:
                seen_ids.add(key)

    for key, ws in ws_by_id.items():
        if key not in seen_ids:
            merged.append(ws)

    return merged


def filter_assets_by_site(assets: list[dict], target_site: str) -> list[dict]:
    """Lọc danh sách tài sản theo tên site (không phân biệt hoa/thường)."""
    if not target_site:
        return assets
    return [a for a in assets if extract_site_name(a).upper() == target_site.upper()]


# KIỂM TRA KẾT NỐI SNIPE-IT
def test_snipeit_connection(session: requests.Session) -> bool:
    url = f"{SNIPEIT_BASE_URL}/hardware"
    try:
        response = session.get(
            url,
            headers=SNIPEIT_HEADERS,
            params={"limit": 1},
            timeout=15,
        )
        response.raise_for_status()
        data = safe_json(response)
        total = data.get("total", 0)
        print(f"[Snipe-IT] Kết nối thành công! Hiện đang có {total} tài sản (hardware) trên hệ thống.")
        return True
    except Exception as e:
        print(f"[Snipe-IT ERROR] Không kết nối được tới Snipe-IT: {e}")
        return False


# GỌI API SNIPE-IT CÓ TỰ ĐỘNG CHỜ KHI GẶP HTTP 429 (RATE LIMIT)
def snipeit_request(
    session: requests.Session,
    method: str,
    url: str,
    max_retries: int = 3,
    **kwargs,
) -> requests.Response:
    for attempt in range(max_retries + 1):
        res = session.request(method, url, headers=SNIPEIT_HEADERS, timeout=15, **kwargs)
        if res.status_code != 429 or attempt == max_retries:
            return res

        body = safe_json(res)
        try:
            wait_sec = int(body.get("retryAfter") or res.headers.get("Retry-After") or 60) + 1
        except (TypeError, ValueError):
            wait_sec = 60
        print(f"  [RATE LIMIT 429] Tạm nghỉ {wait_sec}s rồi thử lại (lần {attempt + 1}/{max_retries})...")
        time.sleep(wait_sec)
    return res


# TẢI TOÀN BỘ TÀI SẢN TRÊN SNIPE-IT 1 LẦN VÀO RAM (INDEX BY_TAG & BY_SERIAL)
def load_all_snipeit_assets(
    session: requests.Session,
    limit: int = 500,
) -> tuple[dict[str, dict], dict[str, dict]] | tuple[None, None]:
    """
    Tải toàn bộ hardware từ Snipe-IT (mỗi lần tối đa 500 dòng) để tránh lỗi 429.
    Trả về (by_tag, by_serial) với key đã lowercase; nếu lỗi kết nối trả về (None, None).
    """
    by_tag: dict[str, dict] = {}
    by_serial: dict[str, dict] = {}
    offset = 0
    total = 0

    try:
        while True:
            res = snipeit_request(
                session,
                "GET",
                f"{SNIPEIT_BASE_URL}/hardware",
                params={"limit": limit, "offset": offset},
            )
            res.raise_for_status()
            data = safe_json(res)
            rows = data.get("rows", [])
            total = data.get("total", len(rows))

            for row in rows:
                tag = _clean_str(row.get("asset_tag")).lower()
                serial = _clean_str(row.get("serial")).lower()
                if tag:
                    by_tag[tag] = row
                if serial:
                    by_serial[serial] = row

            offset += limit
            if not rows or offset >= total:
                break

        print(
            f"[Snipe-IT] Kết nối thành công! Đã nạp {total} tài sản vào RAM "
            f"(by_tag={len(by_tag)}, by_serial={len(by_serial)})."
        )
        return by_tag, by_serial
    except Exception as e:
        print(f"[Snipe-IT ERROR] Không tải được danh sách tài sản từ Snipe-IT: {e}")
        return None, None


# TẢI TỪ ĐIỂN TRA CỨU TỪ SNIPE-IT (STATUS, COMPANY, LOCATION, CATEGORY, MANUFACTURER, MODEL)
def load_snipeit_lookup(session: requests.Session, endpoint: str, limit: int = 500) -> dict[str, int]:
    """Tải danh sách (name lowercase -> id) từ endpoint Snipe-IT."""
    result: dict[str, int] = {}
    offset = 0
    while True:
        res = snipeit_request(
            session,
            "GET",
            f"{SNIPEIT_BASE_URL}/{endpoint}",
            params={"limit": limit, "offset": offset},
        )
        res.raise_for_status()
        data = safe_json(res)
        rows = data.get("rows", [])
        for row in rows:
            name = _clean_str(row.get("name")).lower()
            rid = row.get("id")
            if name and rid is not None and name not in result:
                result[name] = rid
        offset += limit
        if not rows or offset >= data.get("total", len(rows)):
            break
    return result


def load_snipeit_lookups(session: requests.Session) -> dict[str, dict[str, int]] | None:
    """Nạp toàn bộ bảng tham chiếu Snipe-IT vào RAM 1 lần."""
    endpoints = ("statuslabels", "companies", "locations", "categories", "manufacturers", "models")
    lookups: dict[str, dict[str, int]] = {}
    try:
        for ep in endpoints:
            lookups[ep] = load_snipeit_lookup(session, ep)
        print(
            "[Snipe-IT] Đã nạp bảng tra cứu: "
            + ", ".join(f"{ep}={len(lookups[ep])}" for ep in endpoints)
        )
        return lookups
    except Exception as e:
        print(f"[Snipe-IT ERROR] Không tải được bảng tra cứu: {e}")
        return None


def resolve_status_id(state_name: str, lookups: dict[str, dict[str, int]]) -> int:
    """Map state.name bên SDP -> status_id trên Snipe-IT."""
    key = state_name.strip().lower()
    target_label = STATUS_NAME_MAP.get(key, key)
    return lookups["statuslabels"].get(target_label, DEFAULT_STATUS_ID)


def resolve_company_id(site_name: str, lookups: dict[str, dict[str, int]]) -> int:
    """Map site.name bên SDP -> company_id trên Snipe-IT."""
    upper = site_name.strip().upper()
    if upper in SITE_COMPANY_ID_MAP:
        return SITE_COMPANY_ID_MAP[upper]
    return lookups["companies"].get(site_name.strip().lower(), DEFAULT_COMPANY_ID)


def resolve_category_id(
    product_type: str,
    model_name: str,
    os_name: str,
    lookups: dict[str, dict[str, int]],
) -> int:
    """Xác định category_id trên Snipe-IT khi cần tạo mới Model."""
    ml = model_name.lower()
    ol = os_name.lower()
    pt = product_type.strip().lower()

    if pt == "workstation":
        if "ipad" in ml or "ios" in ol:
            cat_name = "tablet"
        elif any(k in ml for k in ("macbook", "thinkpad", "latitude")):
            cat_name = "laptop"
        else:
            cat_name = "workstations"
    else:
        cat_name = PRODUCT_TYPE_CATEGORY_MAP.get(pt, pt)

    return lookups["categories"].get(cat_name, DEFAULT_CATEGORY_ID)


def get_or_create_location_id(
    session: requests.Session,
    site_name: str,
    dept_name: str,
    lookups: dict[str, dict[str, int]],
) -> tuple[int | None, str]:
    """Map Site + Dept -> rtd_location_id (format 'FVD - HR'). Tạo mới nếu chưa có (khi DRY_RUN=False)."""
    if site_name and dept_name:
        loc_name = f"{site_name} - {dept_name}"
    else:
        loc_name = site_name or dept_name

    if not loc_name:
        return None, ""

    loc_key = loc_name.lower()
    if loc_key in lookups["locations"]:
        return lookups["locations"][loc_key], loc_name

    if DRY_RUN:
        return None, f"{loc_name} (sẽ tạo mới)"

    try:
        res = snipeit_request(
            session, "POST", f"{SNIPEIT_BASE_URL}/locations", json={"name": loc_name}
        )
        body = safe_json(res)
        if res.ok and body.get("status") == "success":
            new_id = body.get("payload", {}).get("id")
            if new_id is not None:
                lookups["locations"][loc_key] = new_id
                print(f"  [LOCATION CREATE] '{loc_name}' -> id={new_id}")
                return new_id, loc_name
        print(f"  [LOCATION FAIL] '{loc_name}' -> HTTP {res.status_code} | {body}")
    except Exception as e:
        print(f"  [LOCATION FAIL] '{loc_name}' -> Exception: {e}")
    return None, loc_name


def get_or_create_manufacturer_id(
    session: requests.Session,
    manufacturer_name: str,
    lookups: dict[str, dict[str, int]],
) -> int | None:
    if not manufacturer_name:
        return None
    key = manufacturer_name.lower()
    if key in lookups["manufacturers"]:
        return lookups["manufacturers"][key]
    if DRY_RUN:
        return None
    try:
        res = snipeit_request(
            session, "POST", f"{SNIPEIT_BASE_URL}/manufacturers", json={"name": manufacturer_name}
        )
        body = safe_json(res)
        if res.ok and body.get("status") == "success":
            new_id = body.get("payload", {}).get("id")
            if new_id is not None:
                lookups["manufacturers"][key] = new_id
                print(f"  [MANUFACTURER CREATE] '{manufacturer_name}' -> id={new_id}")
                return new_id
    except Exception as e:
        print(f"  [MANUFACTURER FAIL] '{manufacturer_name}' -> Exception: {e}")
    return None


def get_or_create_model_id(
    session: requests.Session,
    model_name: str,
    manufacturer_name: str,
    product_type: str,
    os_name: str,
    lookups: dict[str, dict[str, int]],
) -> tuple[int, str]:
    """Map model name -> model_id. Tự tạo mới kèm category_id & manufacturer_id nếu chưa có."""
    if not model_name:
        return DEFAULT_MODEL_ID, "(mặc định)"

    model_key = model_name.lower()
    if model_key in lookups["models"]:
        return lookups["models"][model_key], model_name

    if DRY_RUN:
        return DEFAULT_MODEL_ID, f"{model_name} (sẽ tạo mới)"

    category_id = resolve_category_id(product_type, model_name, os_name, lookups)
    model_payload: dict = {"name": model_name, "category_id": category_id}
    manufacturer_id = get_or_create_manufacturer_id(session, manufacturer_name, lookups)
    if manufacturer_id is not None:
        model_payload["manufacturer_id"] = manufacturer_id

    try:
        res = snipeit_request(session, "POST", f"{SNIPEIT_BASE_URL}/models", json=model_payload)
        body = safe_json(res)
        if res.ok and body.get("status") == "success":
            new_id = body.get("payload", {}).get("id")
            if new_id is not None:
                lookups["models"][model_key] = new_id
                print(f"  [MODEL CREATE] '{model_name}' (cat={category_id}) -> id={new_id}")
                return new_id, model_name
        print(f"  [MODEL FAIL] '{model_name}' -> HTTP {res.status_code} | {body}")
    except Exception as e:
        print(f"  [MODEL FAIL] '{model_name}' -> Exception: {e}")
    return DEFAULT_MODEL_ID, f"{model_name} (fallback id={DEFAULT_MODEL_ID})"


# HÀM ĐẨY / CẬP NHẬT 1 TÀI SẢN SANG SNIPE-IT
def push_asset_to_snipeit(
    session: requests.Session,
    asset: dict,
    by_tag: dict[str, dict],
    by_serial: dict[str, dict],
    lookups: dict[str, dict[str, int]],
) -> str:
    asset_id = asset.get("id")
    name = (asset.get("name") or "Unknown").strip()

    # Lấy asset_tag; nếu trống thì tự sinh theo ID của SDP (SDP-{id})
    raw_tag = asset.get("asset_tag")
    if isinstance(raw_tag, str) and raw_tag.strip():
        asset_tag = raw_tag.strip()
        is_auto_tag = False
    elif asset_id is not None:
        asset_tag = f"SDP-{asset_id}"
        is_auto_tag = True
    else:
        print(f"  [SKIP] Thiếu cả asset_tag lẫn id cho tài sản name='{name}'")
        return "skip"

    serial = extract_serial(asset)
    site_name = extract_site_name(asset)
    dept_name = extract_nested_name(asset, "department")
    state_name = extract_nested_name(asset, "state")
    model_name, manufacturer_name, product_type = extract_model_info(asset)
    os_info = asset.get("operating_system")
    os_name = _clean_str(os_info.get("os") if isinstance(os_info, dict) else os_info)

    status_id = resolve_status_id(state_name, lookups)
    company_id = resolve_company_id(site_name, lookups)
    model_id, model_label = get_or_create_model_id(
        session, model_name, manufacturer_name, product_type, os_name, lookups
    )
    location_id, location_label = get_or_create_location_id(
        session, site_name, dept_name, lookups
    )
    notes = build_notes(asset, site_name, dept_name, state_name, product_type)

    # Tra cứu trong RAM: ưu tiên asset_tag, nếu không thấy thì tra tiếp theo serial
    existing = by_tag.get(asset_tag.lower())
    match_by = "asset_tag" if existing else ""
    if not existing and serial:
        existing = by_serial.get(serial.lower())
        if existing:
            match_by = "serial"

    payload: dict = {
        "name": name,
        "asset_tag": asset_tag,
        "status_id": status_id,
        "model_id": model_id,
        "company_id": company_id,
    }
    if location_id is not None:
        payload["rtd_location_id"] = location_id
    if serial:
        payload["serial"] = serial
    if notes:
        payload["notes"] = notes

    # Nếu khớp theo serial và SDP chỉ dùng tag tự sinh -> giữ nguyên asset_tag cũ trên Snipe-IT
    if existing and match_by == "serial" and is_auto_tag and existing.get("asset_tag"):
        payload["asset_tag"] = existing["asset_tag"]

    tag_note = " (tự sinh)" if is_auto_tag else ""
    match_note = f" [khớp {match_by}]" if existing else ""

    if DRY_RUN:
        if existing:
            snipeit_id = existing.get("id")
            snipeit_tag = existing.get("asset_tag", "")
            print(
                f"  [DRY_RUN][UPDATE] id={snipeit_id}{match_note} | Name='{name}' | "
                f"SDP_Tag='{asset_tag}'{tag_note} | SnipeIT_Tag='{snipeit_tag}' | Serial='{serial}' | "
                f"Status={status_id}({state_name}) | Model='{model_label}' | "
                f"Company={company_id} | Loc='{location_label}'"
            )
            return "updated"
        print(
            f"  [DRY_RUN][CREATE] Name='{name}' | Tag='{asset_tag}'{tag_note} | "
            f"Serial='{serial}' | Status={status_id}({state_name}) | "
            f"Model='{model_label}' | Company={company_id} | Loc='{location_label}'"
        )
        return "created"

    if existing:
        snipeit_id = existing.get("id")
        url = f"{SNIPEIT_BASE_URL}/hardware/{snipeit_id}"
        try:
            res = snipeit_request(session, "PATCH", url, json=payload)
            body = safe_json(res)
            if res.ok and body.get("status") == "success":
                print(
                    f"  [UPDATE] Đã cập nhật{match_note}: {name} "
                    f"(tag={payload['asset_tag']}, id={snipeit_id})"
                )
                return "updated"
            print(
                f"  [FAIL][UPDATE] {name} (tag={payload['asset_tag']}, id={snipeit_id}) "
                f"-> HTTP {res.status_code} | {body}"
            )
            return "fail"
        except Exception as e:
            print(f"  [FAIL][UPDATE] {name} (tag={payload['asset_tag']}, id={snipeit_id}) -> Exception: {e}")
            return "fail"

    url = f"{SNIPEIT_BASE_URL}/hardware"
    try:
        res = snipeit_request(session, "POST", url, json=payload)
        body = safe_json(res)
        if res.ok and body.get("status") == "success":
            created_obj = body.get("payload") if isinstance(body.get("payload"), dict) else {}
            if created_obj:
                by_tag[payload["asset_tag"].lower()] = created_obj
                if serial:
                    by_serial[serial.lower()] = created_obj
            print(f"  [CREATE] Đã tạo tài sản: {name} (tag={payload['asset_tag']})")
            return "created"
        print(f"  [FAIL][CREATE] {name} (tag={payload['asset_tag']}) -> HTTP {res.status_code} | {body}")
        return "fail"
    except Exception as e:
        print(f"  [FAIL][CREATE] {name} (tag={payload['asset_tag']}) -> Exception: {e}")
        return "fail"


# CHẠY CHƯƠNG TRÌNH
if __name__ == "__main__":
    print(f"=== BẮT ĐẦU KIỂM TRA ĐỒNG BỘ SDP -> SNIPE-IT (SITE={TARGET_SITE}, DRY_RUN={DRY_RUN}) ===")

    if not validate_tokens():
        sys.exit(1)

    stats = {"created": 0, "updated": 0, "fail": 0, "skip": 0}
    auto_tag_count = 0
    has_serial_count = 0

    with requests.Session() as session:
        by_tag, by_serial = load_all_snipeit_assets(session)
        if by_tag is None or by_serial is None:
            sys.exit(1)

        lookups = load_snipeit_lookups(session)
        if lookups is None:
            sys.exit(1)

        raw_assets = get_all_sdp_records(session, "assets", row_count=SDP_PAGE_SIZE)
        raw_workstations = get_all_sdp_records(session, "workstations", row_count=SDP_PAGE_SIZE)
        all_assets = merge_assets_and_workstations(raw_assets, raw_workstations)
        assets = filter_assets_by_site(all_assets, TARGET_SITE)
        if TARGET_SITE:
            print(
                f"[SDP] Hoàn tất quét: /assets={len(raw_assets)}, /workstations={len(raw_workstations)}, "
                f"sau gộp={len(all_assets)} | Thuộc site '{TARGET_SITE}': {len(assets)} tài sản."
            )
        else:
            print(
                f"[SDP] Hoàn tất quét: /assets={len(raw_assets)}, /workstations={len(raw_workstations)}, "
                f"sau gộp={len(all_assets)} tài sản."
            )
        if not assets:
            sys.exit(1)

        site_label = TARGET_SITE or "TẤT CẢ"
        print(f"\n--- DUYỆT {len(assets)} TÀI SẢN {site_label} ---")
        for item in assets:
            raw_tag = item.get("asset_tag")
            if not (isinstance(raw_tag, str) and raw_tag.strip()) and item.get("id") is not None:
                auto_tag_count += 1
            if extract_serial(item):
                has_serial_count += 1

            result = push_asset_to_snipeit(session, item, by_tag, by_serial, lookups)
            stats[result] = stats.get(result, 0) + 1

    print(f"\n=== TỔNG KẾT (DRY_RUN={DRY_RUN}) ===")
    print(f"Tổng tài sản FVD: {len(assets)}")
    print(f"  - Có sẵn Serial: {has_serial_count} | Phải tự sinh tag (SDP-ID): {auto_tag_count}")
    print(
        f"CREATED: {stats['created']} | UPDATED: {stats['updated']} | "
        f"FAIL: {stats['fail']} | SKIP: {stats['skip']}"
    )