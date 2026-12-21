import json
import os
import sys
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


# ĐỌC DANH SÁCH TÀI SẢN TỪ SERVICEDESK PLUS
def get_sdp_assets(session: requests.Session, row_count: int = 10) -> list[dict]:
    url = f"{SDP_BASE_URL}/assets"
    params = {
        "input_data": json.dumps({
            "list_info": {
                "row_count": row_count,
                "start_index": 1,
            }
        })
    }
    try:
        response = session.get(
            url,
            headers=SDP_HEADERS,
            params=params,
            verify=False,
            timeout=15,
        )
        response.raise_for_status()
        data = safe_json(response)
        assets = data.get("assets", [])
        print(f"[SDP] Đọc thành công {len(assets)} tài sản (lấy mẫu {row_count} dòng đầu).")
        return assets
    except Exception as e:
        print(f"[SDP ERROR] Không đọc được dữ liệu từ ServiceDesk Plus: {e}")
        return []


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


# HÀM ĐẨY 1 TÀI SẢN SANG SNIPE-IT
def push_asset_to_snipeit(session: requests.Session, asset: dict) -> str:
    asset_id = asset.get("id")
    name = (asset.get("name") or "Unknown").strip()
    raw_tag = asset.get("asset_tag")
    asset_tag = raw_tag.strip() if isinstance(raw_tag, str) and raw_tag.strip() else ""
    serial = (asset.get("serial_number") or "").strip()

    if not asset_tag:
        if DRY_RUN:
            fallback_tag = f"SDP-{asset_id}" if asset_id is not None else f"MISSING-{name}"
            print(f"  [DRY_RUN][WARN] Thiếu asset_tag -> tạm hiển thị '{fallback_tag}' | Name='{name}' | Serial='{serial}'")
            return "skip"
        print(f"  [SKIP] Thiếu asset_tag cho tài sản id={asset_id}, name='{name}'")
        return "skip"

    payload = {
        "name": name,
        "asset_tag": asset_tag,
        "serial": serial,
        "status_id": DEFAULT_STATUS_ID,
        "model_id": DEFAULT_MODEL_ID,
    }

    if DRY_RUN:
        print(f"  [DRY_RUN] Sẽ đồng bộ: Name='{name}' | Tag='{asset_tag}' | Serial='{serial}'")
        return "ok"

    url = f"{SNIPEIT_BASE_URL}/hardware"
    try:
        res = session.post(url, headers=SNIPEIT_HEADERS, json=payload, timeout=15)
        body = safe_json(res)
        if res.ok and body.get("status") == "success":
            print(f"  [OK] Đã tạo tài sản: {name} (tag={asset_tag})")
            return "ok"
        print(f"  [FAIL] {name} (tag={asset_tag}) -> HTTP {res.status_code} | {body}")
        return "fail"
    except Exception as e:
        print(f"  [FAIL] {name} (tag={asset_tag}) -> Exception: {e}")
        return "fail"


# CHẠY CHƯƠNG TRÌNH
if __name__ == "__main__":
    print("=== BẮT ĐẦU KIỂM TRA ĐỒNG BỘ SDP -> SNIPE-IT ===")

    if not validate_tokens():
        sys.exit(1)

    stats = {"ok": 0, "fail": 0, "skip": 0}

    with requests.Session() as session:
        if not test_snipeit_connection(session):
            sys.exit(1)

        assets = get_sdp_assets(session, row_count=10)
        if not assets:
            sys.exit(1)

        print("\n--- CẤU TRÚC JSON MẪU CỦA 1 TÀI SẢN TRÊN SDP ---")
        print(json.dumps(assets[0], indent=2, ensure_ascii=False))
        print("------------------------------------------------\n")

        for item in assets:
            result = push_asset_to_snipeit(session, item)
            stats[result] = stats.get(result, 0) + 1

    print(f"\n=== TỔNG KẾT (DRY_RUN={DRY_RUN}) ===")
    print(f"OK: {stats['ok']} | FAIL: {stats['fail']} | SKIP: {stats['skip']}")