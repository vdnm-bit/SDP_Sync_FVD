import json
import os
import sys
from pathlib import Path
from urllib.parse import quote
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

# ID mặc định trên Snipe-IT
DEFAULT_STATUS_ID = 2
DEFAULT_MODEL_ID = 1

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


def _clean_str(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def extract_asset_serial(asset: dict) -> str:
    """Cho /api/v3/assets (Printer, Switch, Router, AP...): org -> discovered."""
    return (
        _clean_str(asset.get("org_serial_number"))
        or _clean_str(asset.get("discovered_serial_number"))
    )


def extract_workstation_serial(ws: dict) -> str:
    """Cho /api/v3/workstations (Laptop, Desktop, Tablet, Others)."""
    org_serial = _clean_str(ws.get("org_serial_number"))
    cs = ws.get("computer_system") if isinstance(ws.get("computer_system"), dict) else {}
    service_tag = _clean_str(cs.get("service_tag"))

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


# TRA CỨU TÀI SẢN TRÊN SNIPE-IT THEO ASSET_TAG
def find_snipeit_asset_by_tag(
    session: requests.Session,
    asset_tag: str,
) -> tuple[dict | None, str | None]:
    """
    Trả về (asset_dict, None) nếu tìm thấy,
    (None, None) nếu chưa tồn tại,
    (None, error_msg) nếu lỗi kết nối/API.
    """
    encoded_tag = quote(asset_tag, safe="")
    url = f"{SNIPEIT_BASE_URL}/hardware/bytag/{encoded_tag}"
    try:
        res = session.get(url, headers=SNIPEIT_HEADERS, timeout=15)
        body = safe_json(res)
        if res.status_code == 404:
            return None, None
        if not res.ok:
            return None, f"HTTP {res.status_code} | {body}"
        if body.get("status") == "error":
            return None, None
        if body.get("id") is not None:
            return body, None
        return None, None
    except Exception as e:
        return None, f"Exception: {e}"


# HÀM ĐẨY / CẬP NHẬT 1 TÀI SẢN SANG SNIPE-IT
def push_asset_to_snipeit(session: requests.Session, asset: dict) -> str:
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

    payload = {
        "name": name,
        "asset_tag": asset_tag,
        "status_id": DEFAULT_STATUS_ID,
        "model_id": DEFAULT_MODEL_ID,
    }
    if serial:
        payload["serial"] = serial

    existing, lookup_err = find_snipeit_asset_by_tag(session, asset_tag)
    if lookup_err:
        print(f"  [FAIL] Tra cứu {name} (tag={asset_tag}) -> {lookup_err}")
        return "fail"

    tag_note = " (tự sinh)" if is_auto_tag else ""

    if DRY_RUN:
        if existing:
            snipeit_id = existing.get("id")
            print(
                f"  [DRY_RUN][UPDATE] id={snipeit_id} | Name='{name}' | "
                f"Tag='{asset_tag}'{tag_note} | Serial='{serial}'"
            )
            return "updated"
        print(
            f"  [DRY_RUN][CREATE] Name='{name}' | "
            f"Tag='{asset_tag}'{tag_note} | Serial='{serial}'"
        )
        return "created"

    if existing:
        snipeit_id = existing.get("id")
        url = f"{SNIPEIT_BASE_URL}/hardware/{snipeit_id}"
        try:
            res = session.patch(url, headers=SNIPEIT_HEADERS, json=payload, timeout=15)
            body = safe_json(res)
            if res.ok and body.get("status") == "success":
                print(f"  [UPDATE] Đã cập nhật: {name} (tag={asset_tag}, id={snipeit_id})")
                return "updated"
            print(f"  [FAIL][UPDATE] {name} (tag={asset_tag}, id={snipeit_id}) -> HTTP {res.status_code} | {body}")
            return "fail"
        except Exception as e:
            print(f"  [FAIL][UPDATE] {name} (tag={asset_tag}, id={snipeit_id}) -> Exception: {e}")
            return "fail"

    url = f"{SNIPEIT_BASE_URL}/hardware"
    try:
        res = session.post(url, headers=SNIPEIT_HEADERS, json=payload, timeout=15)
        body = safe_json(res)
        if res.ok and body.get("status") == "success":
            print(f"  [CREATE] Đã tạo tài sản: {name} (tag={asset_tag})")
            return "created"
        print(f"  [FAIL][CREATE] {name} (tag={asset_tag}) -> HTTP {res.status_code} | {body}")
        return "fail"
    except Exception as e:
        print(f"  [FAIL][CREATE] {name} (tag={asset_tag}) -> Exception: {e}")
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
        if not test_snipeit_connection(session):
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

            result = push_asset_to_snipeit(session, item)
            stats[result] = stats.get(result, 0) + 1

    print(f"\n=== TỔNG KẾT (DRY_RUN={DRY_RUN}) ===")
    print(f"Tổng tài sản FVD: {len(assets)}")
    print(f"  - Có sẵn Serial: {has_serial_count} | Phải tự sinh tag (SDP-ID): {auto_tag_count}")
    print(
        f"CREATED: {stats['created']} | UPDATED: {stats['updated']} | "
        f"FAIL: {stats['fail']} | SKIP: {stats['skip']}"
    )