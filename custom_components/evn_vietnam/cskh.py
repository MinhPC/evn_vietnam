"""Client cho cổng EVN CSKH dùng chung cả nước (cskh.evn.com.vn).

Đăng nhập cổng chung -> /user/switch/<mã KH> lấy token riêng của mã đó ->
đọc số liệu ở máy chủ của miền (/public/allconfig, khoá URL_API) qua /api/evn/...
Hiện chỉ dùng cho EVNCPC.

Luồng API tham khảo từ https://github.com/tongtbgl/cskh_evn_info (MIT, (c) 2026 tongtb).
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from urllib.parse import quote

import aiohttp

from .const import (
    CONF_ERR_CANNOT_CONNECT,
    CONF_ERR_INVALID_AUTH,
    CONF_ERR_INVALID_ID,
    CONF_ERR_NO_MONITOR,
    CONF_ERR_UNKNOWN,
    CONF_SUCCESS,
    ID_ECON_DAILY_NEW,
    ID_ECON_DAILY_OLD,
    ID_ECON_MONTHLY_NEW,
    ID_ECON_TOTAL_NEW,
    ID_ECON_TOTAL_OLD,
    ID_FROM_DATE,
    ID_LOADSHEDDING,
    ID_LOADSHEDDING_LIST,
    ID_M_PAYMENT_NEEDED,
    ID_PAYMENT_NEEDED,
    ID_UNPAID_COUNT,
    STATUS_LOADSHEDDING,
    STATUS_N_PAYMENT_NEEDED,
    STATUS_PAYMENT_NEEDED,
)

_LOGGER = logging.getLogger(__name__)

API = "https://cskh.evn.com.vn/cskh/v1"
# Token chỉ được gửi tới máy chủ thuộc các tên miền EVN này
_HOST_RE = re.compile(
    r"https://[a-z0-9.-]+\.(cpc\.vn|npc\.com\.vn|evnspc\.vn|evnhanoi\.vn|evnhcmc\.vn|evn\.com\.vn)(/|$)"
)
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_TIMEOUT = aiohttp.ClientTimeout(total=40)
_VN_TZ = timezone(timedelta(hours=7))
_POSTPONED = ("1", "true", "y", "yes", "hoãn", "đã hoãn")


class CSKHError(Exception):
    """Lỗi kèm status code (CONF_ERR_*) để trả về cho EVNAPI."""

    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status


def _num(value) -> float | None:
    """'3.107,48' / '3107.48' / '307.800 đ' / 5.06 -> float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"[^\d,.\-]", "", str(value))
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", text):
        text = text.replace(".", "")
    try:
        return float(text)
    except ValueError:
        return None


def _day(value) -> date | None:
    try:
        return datetime.strptime(str(value).split()[0], "%d/%m/%Y").date()
    except (ValueError, IndexError):
        return None


def _by_day(rows: list, field: str) -> dict[date, float]:
    """Gộp theo ngày: có biểu tổng (KT) thì lấy KT, công tơ 3 giá thì cộng BT+CD+TD."""
    days: dict[date, dict[str, float]] = {}
    for row in rows:
        day, value = _day(row.get("NGAY")), _num(row.get(field))
        if day and value is not None:
            days.setdefault(day, {})[str(row.get("BCS") or "KT").upper()] = value

    result = {}
    for day, registers in days.items():
        parts = [registers[k] for k in ("BT", "CD", "TD") if k in registers]
        if "KT" in registers:
            result[day] = registers["KT"]
        elif parts:
            result[day] = round(sum(parts), 3)
    return result


def parse_consumption(kwh_rows: list, reading_rows: list, today: date) -> dict:
    """Chuyển sản lượng + chỉ số theo ngày sang các ID chung của integration."""
    kwh = _by_day(kwh_rows, "DIEN_TTHU")
    readings = _by_day(reading_rows, "CHISO_MOI")

    # Ngày hôm nay chưa chốt nên không tính
    closed = sorted(d for d in kwh if d < today)
    if not closed:
        raise CSKHError(CONF_ERR_NO_MONITOR, "Không có sản lượng theo ngày")

    latest = closed[-1]
    previous = closed[-2] if len(closed) > 1 else None

    # Tháng của ngày chốt gần nhất: ngày mùng 1 vẫn còn là số của tháng trước
    month_start = latest.replace(day=1)
    monthly = round(sum(kwh[d] for d in closed if d >= month_start), 2)

    # Chỉ số đầu tháng = chỉ số cuối cùng trước tháng, nếu không có thì chỉ số sớm nhất
    before = [d for d in readings if d < month_start]
    start_day = max(before) if before else min(readings, default=None)
    end_day = max((d for d in readings if d <= today), default=None)

    return {
        ID_ECON_DAILY_NEW: round(kwh[latest], 2),
        ID_ECON_DAILY_OLD: round(kwh[previous], 2) if previous else None,
        ID_ECON_MONTHLY_NEW: monthly,
        ID_ECON_TOTAL_NEW: round(readings[end_day], 2) if end_day else None,
        ID_ECON_TOTAL_OLD: round(readings[start_day], 2) if start_day else None,
        ID_FROM_DATE: month_start,
        "to_date": latest,
        "previous_date": previous or latest - timedelta(days=1),
    }


def parse_payment(bills: list | None) -> dict:
    """Trạng thái nợ từ danh sách hóa đơn hiện tại (None/rỗng = không rõ)."""
    if not bills:
        return {
            ID_PAYMENT_NEEDED: CONF_ERR_UNKNOWN,
            ID_M_PAYMENT_NEEDED: 0,
            ID_UNPAID_COUNT: None,
        }

    debts = [
        bill
        for bill in bills
        if bill.get("TTRANG_TTOAN") == "CHUATT"
        or (
            bill.get("TTRANG_TTOAN") == "TTOANMOTPHAN"
            and bill.get("LOAI_PSINH") != "TH"
        )
    ]
    return {
        ID_PAYMENT_NEEDED: STATUS_PAYMENT_NEEDED if debts else STATUS_N_PAYMENT_NEEDED,
        ID_M_PAYMENT_NEEDED: int(sum(abs(_num(b.get("TONG_NO")) or 0) for b in debts)),
        ID_UNPAID_COUNT: len(debts),
    }


def _time(value) -> datetime | None:
    """'01/01/2027 08:00[:00]' (giờ Việt Nam) -> datetime."""
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(str(value).strip(), fmt)
        except ValueError:
            pass
    return None


def parse_outages(rows: list | None, now: datetime) -> dict:
    """Lịch ngừng cấp điện -> ID chung. ID_LOADSHEDDING = False nghĩa là không rõ.

    Chuỗi trả về theo đúng dạng "từ ... đến ..." để formatted_result() xử lý chung.
    """
    if rows is None:
        return {ID_LOADSHEDDING: False}

    windows, unreadable = [], False
    for row in rows:
        if str(row.get("TTHAI_HOAN") or "").strip().lower() in _POSTPONED:
            continue
        start, end = _time(row.get("TGIAN_BDAU")), _time(row.get("TGIAN_KTHUC"))
        if not start or not end:
            unreadable = True
        elif end > now:
            windows.append((start, end))

    # Có dòng nhưng không đọc được thì đừng báo "không có lịch"
    if unreadable and not windows:
        _LOGGER.warning("Không đọc được lịch cắt điện: %s", rows[:1])
        return {ID_LOADSHEDDING: False}

    texts = [
        f"từ {start:%H:%M:%S} ngày {start:%d/%m/%Y} đến {end:%H:%M:%S} ngày {end:%d/%m/%Y}"
        for start, end in sorted(set(windows))
    ]
    return {
        ID_LOADSHEDDING: texts[0] if texts else STATUS_LOADSHEDDING,
        ID_LOADSHEDDING_LIST: texts,
    }


class CSKHClient:
    """Phiên đăng nhập cổng EVN CSKH của một tài khoản."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._token: str | None = None
        self._refresh_token: str | None = None
        self._device_id = ""

    async def _request(self, method: str, url: str, token=None, body=None):
        """-> (HTTP status, dict). Lỗi mạng -> CSKHError(cannot_connect)."""
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            "X-deviceId": self._device_id,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            # Không theo chuyển hướng để token không bị gửi sang máy chủ khác
            async with self._session.request(
                method,
                url,
                headers=headers,
                json=body,
                timeout=_TIMEOUT,
                allow_redirects=False,
            ) as resp:
                status, text = resp.status, await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise CSKHError(CONF_ERR_CANNOT_CONNECT, str(err)) from err
        try:
            payload = json.loads(text, strict=False)
        except ValueError:
            payload = {}
        return status, payload if isinstance(payload, dict) else {}

    async def _data(self, method: str, url: str, token=None, body=None):
        status, payload = await self._request(method, url, token, body)
        if status == 401:
            self._token = None
            raise CSKHError(CONF_ERR_INVALID_AUTH, "Phiên đăng nhập hết hạn")
        if status != 200 or payload.get("success") is not True:
            raise CSKHError(
                CONF_ERR_CANNOT_CONNECT,
                f"{url.rsplit('/', 1)[-1]}: HTTP {status} {payload.get('message') or ''}",
            )
        return payload.get("data")

    async def _rows(self, method: str, url: str, token=None, body=None) -> list:
        data = await self._data(method, url, token, body)
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

    async def login(self, username: str, password: str) -> str:
        """Làm mới phiên bằng refresh token, không được thì đăng nhập lại."""
        self._device_id = hashlib.sha256(username.encode()).hexdigest()[:16]
        self._token = None
        try:
            if self._refresh_token:
                status, payload = await self._request(
                    "POST",
                    f"{API}/auth/refresh",
                    body={
                        "refreshToken": self._refresh_token,
                        "maKhachhang": None,
                        "donviquanly": None,
                    },
                )
                data = payload.get("data")
                if status == 200 and isinstance(data, dict) and data.get("accessToken"):
                    self._token = data["accessToken"]
                    self._refresh_token = data.get("refreshToken") or self._refresh_token
                    return CONF_SUCCESS
                self._refresh_token = None

            return await self._password_login(username, password)
        except CSKHError as err:
            _LOGGER.error("Không đăng nhập được EVN CSKH: %s", err)
            return err.status

    async def _password_login(self, username: str, password: str) -> str:
        # Đổi số điện thoại / mã KH sang tên đăng nhập thật
        status, payload = await self._request(
            "POST", f"{API}/auth/checkAccInUse", body={"phone": username}
        )
        if status >= 500 or status == 429:
            raise CSKHError(CONF_ERR_CANNOT_CONNECT, f"Máy chủ EVN đang bận ({status})")
        account = payload.get("data")
        if payload.get("success") is True and account is None:
            return CONF_ERR_INVALID_AUTH
        account = account if isinstance(account, dict) else {}
        if account.get("isDefaultPassVneid"):
            _LOGGER.error("Tài khoản EVN CSKH còn mật khẩu mặc định, hãy đổi trong app")
            return CONF_ERR_INVALID_AUTH

        status, payload = await self._request(
            "POST",
            f"{API}/auth/login",
            body={
                "username": account.get("username") or username,
                "password": password,
                "deviceInfo": {"deviceId": self._device_id, "deviceType": "Web"},
            },
        )
        data = payload.get("data")
        if isinstance(data, dict) and data.get("accessToken"):
            self._token = data["accessToken"]
            self._refresh_token = data.get("refreshToken")
            return CONF_SUCCESS

        if "CAPTCHA" in json.dumps(payload).upper():
            raise CSKHError(
                CONF_ERR_CANNOT_CONNECT,
                "EVN đòi captcha, hãy đăng nhập một lần trên cskh.evn.com.vn",
            )
        if status in (400, 401, 403, 417):
            return CONF_ERR_INVALID_AUTH
        if status >= 500 or status == 429:
            raise CSKHError(CONF_ERR_CANNOT_CONNECT, f"Máy chủ EVN đang bận ({status})")
        return CONF_ERR_UNKNOWN

    async def fetch(self, customer_id: str) -> dict:
        """Lấy số liệu của một mã khách hàng -> dict theo ID chung."""
        if not self._token:
            return {"status": CONF_ERR_INVALID_AUTH, "data": "Chưa đăng nhập"}
        try:
            return {"status": CONF_SUCCESS, **await self._fetch(customer_id)}
        except CSKHError as err:
            return {"status": err.status, "data": str(err)}

    async def _fetch(self, customer_id: str) -> dict:
        customers = await self._rows("GET", f"{API}/user/me", self._token)
        customer = next((c for c in customers if c.get("maKhang") == customer_id), None)
        if customer is None:
            raise CSKHError(CONF_ERR_INVALID_ID, "Tài khoản không có mã khách hàng này")

        config = await self._rows("GET", f"{API}/public/allconfig", self._token)
        hosts = {
            row.get("subdivisionid"): row["value"].rstrip("/")
            for row in config
            if row.get("key") == "URL_API" and _HOST_RE.match(str(row.get("value")))
        }

        switched = await self._data(
            "GET", f"{API}/user/switch/{quote(customer_id, safe='')}", self._token
        )
        switched = switched if isinstance(switched, dict) else {}
        token = switched.get("accessToken")
        host = hosts.get((switched.get("data") or {}).get("maDviCaptct"))
        if not token or not host:
            raise CSKHError(CONF_ERR_UNKNOWN, "Không chọn được mã khách hàng")
        base = f"{host}/api/evn"

        points = await self._rows("GET", f"{base}/customers/diemdo", token)
        point = (points[0].get("MA_DDO") if points else None) or f"{customer_id}001"

        # Lấy 35 ngày để ngày mùng 1 vẫn đủ cả tháng trước và chỉ số chốt trước tháng đó
        today = date.today()
        body = {
            "MA_DVIQLY": customer.get("maDviqly"),
            "MA_DDO": point,
            "TU_NGAY": (today - timedelta(days=35)).strftime("%d/%m/%Y"),
            "DEN_NGAY": today.strftime("%d/%m/%Y"),
        }
        result = parse_consumption(
            await self._rows("POST", f"{base}/tracuu/diennangngay", token, body),
            await self._rows("POST", f"{base}/tracuu/chisongay", token, body),
            today,
        )

        try:
            bills = await self._rows("POST", f"{base}/tracuu/hoadon", token)
        except CSKHError as err:
            _LOGGER.warning("Không lấy được hóa đơn: %s", err)
            bills = None
        result.update(parse_payment(bills))

        # Đang cắt (từ hôm qua) và sắp cắt trong 30 ngày tới
        try:
            outages = await self._rows(
                "POST",
                f"{base}/tracuu/ngungcapdien",
                token,
                {
                    "TU_NGAY": (today - timedelta(days=1)).strftime("%d/%m/%Y"),
                    "DEN_NGAY": (today + timedelta(days=30)).strftime("%d/%m/%Y"),
                },
            )
        except CSKHError as err:
            _LOGGER.warning("Không lấy được lịch cắt điện: %s", err)
            outages = None
        now = datetime.now(_VN_TZ).replace(tzinfo=None)
        result.update(parse_outages(outages, now))
        return result
