"""Use the school portal's room and reservation APIs in the Playwright session."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from time import monotonic, sleep
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import (
    APIRequestContext,
    Error as PlaywrightError,
    Page,
    Response,
    TimeoutError as PlaywrightTimeout,
)

from auth import PortalSession, read_portal_session
from availability import Slot, available_slots, booking_slot_available
from config import BEIJING, Booking

HOST = "studyroom.ecnu.edu.cn"
API_ROOT = f"https://{HOST}/ic-web"
ROOM_KIND = 1
PAGE_SIZE = 20
ROOM_PAGE_SIZE = 10
ROOM_QUERY_INTERVAL = 2.0
OPERATIONS = {
    "sysConfig/public": "读取站点配置",
    "roomMenu": "读取空间菜单",
    "account/getMembers": "查询参与者",
    "reserve/resvInfo": "查询我的预约",
    "reserve/bulkAdd": "提交预约",
}


class SiteError(Exception):
    pass


class SessionExpired(SiteError):
    pass


class BookingUncertain(SiteError):
    pass


class PortalReads:
    """Reuse configuration and menu responses from the portal's own navigation."""

    paths = {
        "/ic-web/sysConfig/public": "sysConfig/public",
        "/ic-web/roomMenu": "roomMenu",
    }

    def __init__(self):
        self.responses: dict[str, Response] = {}

    def observe(self, response: Response) -> None:
        url = urlsplit(response.url)
        endpoint = self.paths.get(url.path)
        if (
            endpoint
            and (url.scheme, url.netloc) == ("https", HOST)
            and response.request.method == "GET"
            and (endpoint != "roomMenu" or response.request.headers.get("token"))
        ):
            self.responses[endpoint] = response

    def get(self, endpoint: str, page: Page) -> Response | None:
        match = self.responses.get(endpoint)
        if match is not None or endpoint not in self.paths.values():
            return match
        try:
            page.wait_for_event(
                "response", lambda _: endpoint in self.responses, timeout=2_500
            )
        except PlaywrightTimeout:
            return None
        return self.responses[endpoint]


@dataclass(frozen=True)
class Room:
    room_id: str
    name: str
    campus: str
    slots: tuple[Slot, ...]
    spans_days: bool = False


@dataclass(frozen=True)
class Selection:
    room: Room
    details: dict[str, Any]
    fixed: bool


@dataclass(frozen=True)
class Reservation:
    number: str | None


@dataclass(frozen=True)
class RoomGroup:
    filters: dict[str, Any]
    label: str
    campus: str
    fixed: bool
    spans_days: bool


def _records(value: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise SiteError(f"{label}返回了无法识别的数据。")
    return value


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _name(value: Any) -> str:
    return str(value or "").split("|", maxsplit=1)[0].strip()


def _room_groups(menu: list[dict[str, Any]], layout: int) -> list[RoomGroup]:
    groups = []
    for item in menu:
        nodes = None
        if layout == 2:
            nodes = item.get("children")
        elif layout == 3:
            nodes = item.get("kindList") or item.get("children")
        nodes = nodes if nodes is not None else [item]
        for node in _records(nodes, "空间分组"):
            identity = node.get("id") if layout == 2 else node.get("kindId")
            if identity is None:
                raise SiteError("空间分组缺少标识。")
            filters = {"labIds" if layout == 2 else "kindIds": identity}
            if layout == 3 and node.get("campusId") is not None:
                filters["campusId"] = node["campusId"]
            label = _name(node.get("kindName") or node.get("name"))
            campus = _name(node.get("campusName") or item.get("campusName"))
            if not campus and node is not item and layout == 3:
                campus = _name(item.get("name"))
            groups.append(
                RoomGroup(
                    filters,
                    label,
                    campus,
                    layout in (1, 3) and bool(_int(node.get("kindProp")) & 32),
                    _int(node.get("spanDay")) > 0,
                )
            )
    return groups


def _record_time(value: Any) -> datetime | None:
    try:
        if type(value) in (int, float):
            seconds = value / 1000 if value >= 100_000_000_000 else value
            return datetime.fromtimestamp(seconds, BEIJING)
        parsed = datetime.fromisoformat(str(value).replace("/", "-"))
        return parsed.astimezone(BEIJING) if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)
    except (ValueError, OverflowError, OSError):
        return None


class StudyRoom:
    def __init__(
        self,
        page: Page | None,
        portal_reads: PortalReads | None = None,
        *,
        session: PortalSession | None = None,
        request: APIRequestContext | None = None,
    ):
        if page is None and (session is None or request is None):
            raise ValueError("Opening a portal without a page requires a session and a request context.")
        self.page = page
        self.portal_reads = portal_reads
        self.settings: dict[str, Any] | None = None
        self.groups: list[RoomGroup] | None = None
        self.members: list[str | int] | None = None
        self.next_room_query = 0.0
        if page is not None:
            if session is None:
                session = read_portal_session(page)
            if request is None:
                request = page.context.request
        self.request = request
        self.account = session.account
        self.headers = {"token": session.token, "lan": "1", "Referer": f"https://{HOST}/"}

    def _request(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        booking_request = payload is not None
        parse_error = BookingUncertain if booking_request else SiteError
        operation = OPERATIONS.get(endpoint, "提交预约" if booking_request else "查询可用时段")
        cached = None
        if self.page is not None and self.portal_reads is not None and params is None and payload is None:
            try:
                cached = self.portal_reads.get(endpoint, self.page)
            except PlaywrightError:
                raise SiteError(f"{operation}失败。无法读取门户响应。") from None
        if cached is not None:
            return self._read_result(cached, operation, parse_error)
        try:
            response = self.request.fetch(
                f"{API_ROOT}/{endpoint}",
                method="POST" if booking_request else "GET",
                params=params,
                data=payload,
                headers=self.headers,
                timeout=12_000,
                max_redirects=0,
                max_retries=0,
            )
        except PlaywrightError:
            raise parse_error(f"{operation}超时或连接失败。") from None
        try:
            return self._read_result(response, operation, parse_error)
        finally:
            response.dispose()

    @staticmethod
    def _read_result(response: Any, operation: str, parse_error: type[SiteError]) -> dict[str, Any]:
        if response.status in (401, 403):
            raise SessionExpired(f"{operation}失败。预约系统拒绝了登录会话或当前账号权限。")
        if response.status in (301, 302, 303, 307, 308):
            error = BookingUncertain if parse_error is BookingUncertain else SessionExpired
            raise error(f"{operation}收到重定向响应。")
        if response.status == 429:
            retry_after = response.headers.get("retry-after", "")
            when = f"请等待 {retry_after} 秒后重试。" if retry_after.isdecimal() else "请稍后重试。"
            raise SiteError(f"{operation}受到站点限流。{when}")
        if not response.ok:
            error = parse_error if response.status >= 500 or response.status == 408 else SiteError
            raise error(f"{operation}失败。站点返回 HTTP {response.status}。")
        try:
            result = response.json()
        except (ValueError, PlaywrightError):
            raise parse_error(f"{operation}收到了无法识别的响应。") from None
        if not isinstance(result, dict) or type(result.get("code")) is not int:
            raise parse_error(f"{operation}的响应缺少业务状态。")
        if result["code"] == 300:
            raise SessionExpired("预约系统登录已过期。")
        if result["code"] != 0:
            message = " ".join(str(result.get("message") or "请在站点查看详情").split())
            raise SiteError(f"{operation}失败。{message[:300]}")
        return result

    def _settings(self) -> dict[str, Any]:
        if self.settings is None:
            entries = _records(self._request("sysConfig/public").get("data"), "站点配置")
            self.settings = {entry["sysKey"]: entry.get("sysValue") for entry in entries if "sysKey" in entry}
        return self.settings

    def _groups(self) -> list[RoomGroup]:
        if self.groups is None:
            layout = _int(self._settings().get("spaceListType"), 1)
            self.groups = _room_groups(
                _records(self._request("roomMenu").get("data"), "空间菜单"), layout
            )
        return self.groups

    def list_groups(self) -> list[tuple[str, str]]:
        return sorted({(group.campus, group.label) for group in self._groups() if group.label})

    def _room_page(self, filters: dict[str, Any], page: int) -> dict[str, Any]:
        remaining = self.next_room_query - monotonic()
        if remaining > 0:
            sleep(remaining)
        self.next_room_query = monotonic() + ROOM_QUERY_INTERVAL
        room_filter = "kindId" if "labIds" in filters else "labId"
        return self._request(
            "reserve",
            params={**filters, room_filter: "", "page": page, "pageSize": ROOM_PAGE_SIZE},
        )

    def prepare(self, booking: Booking) -> None:
        settings = self._settings()
        if str(settings.get("resvCode")) in ("1", "2"):
            raise SiteError("当前预约要求在门户内完成验证码，请使用网页提交。")
        self._groups()
        self.members = self._resolve_members(booking.participant_ids)

    def _resolve_members(self, participant_ids: tuple[str, ...]) -> list[str | int]:
        members = [self.account]
        for username in participant_ids:
            result = self._request(
                "account/getMembers", params={"key": username, "page": 1, "pageNum": 10}
            )
            matches = {
                row["accNo"] for row in _records(result.get("data"), "参与者查询")
                if row.get("logonName") == username
                and row.get("accNo") is not None
                and _int(row.get("status")) != 2
                and _int(row.get("localstatus")) != 2
            }
            if len(matches) != 1:
                raise SiteError("未找到有效的参与者，请核对 PARTICIPANT_IDS。")
            member = matches.pop()
            if all(str(member) != str(existing) for existing in members):
                members.append(member)
        return members

    def _rooms(
        self,
        day: date,
        room_id: str | None = None,
        *,
        group_name: str | None = None,
        selected_group: RoomGroup | None = None,
    ) -> list[Selection]:
        groups = [selected_group] if selected_group is not None else self._groups()
        if group_name is not None:
            keyword = group_name.strip().casefold()
            groups = [group for group in groups if keyword and keyword in group.label.casefold()]
            if not groups:
                raise SiteError("没有匹配的空间类别。可用 list --groups 查看门户中的类别名称。")

        rooms: dict[str, Selection] = {}
        seen = set()
        now = datetime.now(BEIJING)
        for group in groups:
            identity = (tuple(sorted(group.filters.items())), group.fixed, group.spans_days)
            if identity in seen:
                continue
            seen.add(identity)
            dates = day.strftime("%Y%m%d")
            if group.fixed:
                monday = day - timedelta(days=day.weekday())
                sunday = monday + timedelta(days=6)
                dates = f"{monday:%Y%m%d},{sunday:%Y%m%d}"
            filters = {"sysKind": ROOM_KIND, **group.filters, "resvDates": dates}
            if room_id is not None:
                filters["devIds"] = room_id
            page = 1
            while True:
                result = self._room_page(filters, page)
                rows = _records(result.get("data"), "空间时段")
                for row in rows:
                    raw_id = row.get("devId")
                    if raw_id is None or (room_id is not None and str(raw_id) != room_id):
                        continue
                    selection = self._selection(row, group, day, now)
                    if room_id is not None:
                        return [selection]
                    rooms.setdefault(selection.room.room_id, selection)
                if not rows or page * ROOM_PAGE_SIZE >= _int(result.get("count"), len(rows)):
                    break
                page += 1
        return sorted(rooms.values(), key=lambda item: (item.room.campus, item.room.name, item.room.room_id))

    def list_rooms(self, day: date, *, group_name: str | None = None) -> list[Room]:
        return [selection.room for selection in self._rooms(day, group_name=group_name)]

    @staticmethod
    def _selection(row: dict[str, Any], group: RoomGroup, day: date, now: datetime) -> Selection:
        slots = () if group.spans_days else available_slots(row, day, now, fixed=group.fixed)
        campus = _name(row.get("campusName")) or group.campus or _name(row.get("labName"))
        room = Room(str(row["devId"]), _name(row.get("devName")), campus, slots, group.spans_days)
        return Selection(room, row, group.fixed)

    def _group_for_room(self, row: dict[str, Any]) -> RoomGroup | None:
        row_fields = {"kindIds": "kindId", "labIds": "labId", "campusId": "campusId"}
        return next(
            (
                group for group in self._groups()
                if all(str(row.get(row_fields[key])) == str(value) for key, value in group.filters.items())
            ),
            None,
        )

    def _find_booking_room(self, booking: Booking) -> Selection | None:
        day = booking.booking_date
        self._groups()
        result = self._room_page(
            {"sysKind": ROOM_KIND, "resvDates": day.strftime("%Y%m%d"), "devIds": booking.room_id},
            1,
        )
        row = next(
            (
                row for row in _records(result.get("data"), "目标空间")
                if str(row.get("devId")) == booking.room_id
            ),
            None,
        )
        group = self._group_for_room(row) if row is not None else None
        if row is not None and group is not None and (not group.fixed or group.spans_days):
            return self._selection(row, group, day, datetime.now(BEIJING))

        # Fixed slots use the weekly response. Missing group metadata falls back
        # to the same room groups used by the listing.
        matches = self._rooms(day, booking.room_id, selected_group=group)
        return matches[0] if matches else None

    def select_booking(self, booking: Booking) -> Selection:
        selection = self._find_booking_room(booking)
        if selection is None:
            raise SiteError(f"目标日期未找到空间 ROOM_ID={booking.room_id}。")
        if selection.room.spans_days:
            raise SiteError("该空间使用跨日预约，请在门户中选择时段。")
        if not booking_slot_available(
            selection.details, booking.booking_date, datetime.now(BEIJING),
            booking.start_time, booking.end_time, fixed=selection.fixed,
        ):
            raise SiteError(f"{selection.room.name} 的指定时段当前不可预约。")
        return selection

    def submit(self, booking: Booking, selection: Selection) -> Reservation:
        settings = self._settings()
        if str(settings.get("resvCode")) in ("1", "2"):
            raise SiteError("当前预约要求在门户内完成验证码，请使用网页提交。")
        room = selection.details
        rule = room.get("resvRule") or {}
        limit = _int(rule.get("limit"))
        if limit & 8192:
            raise SiteError("该空间要求上传预约材料，请使用网页提交。")
        needs_theme = selection.fixed or (not limit & 1024 and _int(settings.get("resvthememust")) & ROOM_KIND)
        if needs_theme and not booking.purpose:
            raise SiteError("该空间要求填写主题，请设置 BOOKING_PURPOSE。")
        members = self.members if self.members is not None else self._resolve_members(booking.participant_ids)
        ignore_count_themes = str(settings.get("resvThemeIgnoreNumLimit") or "").split(",")
        enforce_count = not (limit & 16384 or booking.purpose in ignore_count_themes)
        if enforce_count and len(members) < _int(room.get("minUser"), 1):
            raise SiteError("当前参与人数不足，请设置 PARTICIPANT_IDS。")
        max_users = _int(room.get("maxUser"))
        if enforce_count and max_users and len(members) > max_users:
            raise SiteError("参与人数超过该空间的限制。")
        needs_memo = _int(room.get("kindProp")) & 256 or (
            _int(settings.get("resvmemo")) & _int(settings.get("classKindMemoRequired")) & ROOM_KIND
        )
        if needs_memo and not booking.memo:
            raise SiteError("该空间要求填写备注，请设置 BOOKING_MEMO。")
        memo_limit = _int(settings.get("resvmemolen"))
        if booking.memo and memo_limit > 0 and len(booking.memo.encode("utf-16-le")) // 2 > memo_limit:
            raise SiteError(f"BOOKING_MEMO 超过校方表单的 {memo_limit} 字上限。")
        payload = {
            "sysKind": ROOM_KIND,
            "appAccNo": self.account,
            "memberKind": 2 if len(members) > 1 else 1,
            "resvBeginTime": f"{booking.booking_date:%Y-%m-%d} {booking.start_time:%H:%M}:00",
            "resvEndTime": f"{booking.booking_date:%Y-%m-%d} {booking.end_time:%H:%M}:00",
            "testName": booking.purpose or "",
            "resvKind": 2,
            "resvProperty": 0,
            "appUrl": "",
            "resvMember": members,
            "resvDev": [room["devId"]],
            "memo": booking.memo or "",
            "captcha": "",
            "addServices": [],
        }
        if selection.fixed:
            response = self._request("reserve/bulkAdd", payload={"reserveInfoList": [payload]})
            data = response.get("data")
            if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
                raise BookingUncertain("无法核实该时段的提交结果。")
            data = data[0]
            if data.get("successfullyInserted") is False:
                message = " ".join(str(data.get("errorMsg") or "").split())
                raise SiteError(f"预约系统拒绝了目标时段。{message[:300]}")
            if data.get("successfullyInserted") is not True:
                raise BookingUncertain("无法核实该时段的提交结果。")
        else:
            data = self._request("reserve", payload=payload).get("data")
        number = data.get("resvId") if isinstance(data, dict) else None
        return Reservation(str(number) if number is not None else None)

    def find_reservation(self, booking: Booking, selection: Selection) -> Reservation | None:
        day = booking.booking_date.isoformat()
        ends_at = datetime.combine(booking.booking_date, booking.end_time, BEIJING)
        page = 1
        while True:
            result = self._request(
                "reserve/resvInfo",
                params={
                    "beginDate": day,
                    "endDate": day,
                    "needStatus": 0,
                    "page": page,
                    "pageNum": PAGE_SIZE,
                    "orderKey": "gmt_create",
                    "orderModel": "desc",
                },
            )
            rows = _records(result.get("data"), "我的预约")
            for row in rows:
                status = _int(row.get("resvStatus"))
                if (
                    str(row.get("appAccNo")) == str(self.account)
                    and _int(row.get("classKind")) == ROOM_KIND
                    and status > 0
                    and not status & (16 | 128 | 512)
                    and _record_time(row.get("resvBeginTime")) == booking.starts_at
                    and _record_time(row.get("resvEndTime")) == ends_at
                    and any(
                        str(device.get("devId")) == selection.room.room_id
                        for device in _records(row.get("resvDevInfoList") or [], "预约空间")
                    )
                ):
                    number = row.get("resvId")
                    return Reservation(str(number) if number is not None else None)
            if not rows or page * PAGE_SIZE >= _int(result.get("count"), len(rows)):
                return None
            page += 1
