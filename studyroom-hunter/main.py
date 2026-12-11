"""List ECNU study rooms or make one scheduled reservation."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from time import sleep

from auth import CachedSessionError, LoginError, open_cached_request, open_site, read_portal_session
from config import BEIJING, Booking, ConfigError, Credentials, load_config
from session_cache import load_session, save_session
from studyroom import BookingUncertain, PortalReads, SessionExpired, SiteError, StudyRoom

ENV_FILE = Path(__file__).resolve().with_name(".env")
SESSION_FILE = ENV_FILE.parent / ".cache" / "session.json"
LOGIN_LEAD = timedelta(minutes=5)


def beijing_now() -> datetime:
    return datetime.now(BEIJING)


def wait_until(
    target: datetime,
    *,
    now: Callable[[], datetime] = beijing_now,
    pause: Callable[[float], None] = sleep,
) -> None:
    while (remaining := (target - now()).total_seconds()) > 0:
        pause(min(remaining, 1.0 if remaining <= 60 else 30.0))


def make_booking(
    site: StudyRoom,
    booking: Booking,
    *,
    now: Callable[[], datetime] = beijing_now,
    pause: Callable[[float], None] = sleep,
    notify: Callable[[str], None] = print,
    refresh: Callable[[], StudyRoom] | None = None,
) -> int:
    if now() < booking.release_at:
        notify(f"已登录，等待北京时间 {booking.release_at:%Y-%m-%d %H:%M:%S} 开约。")
        wait_until(booking.release_at, now=now, pause=pause)
    if now() >= booking.starts_at:
        raise SiteError("目标使用时段已开始。")

    selection = site.select_booking(booking)
    wait_until(booking.release_at, now=now, pause=pause)
    if now() >= booking.starts_at:
        raise SiteError("查询完成时，目标使用时段已开始。")

    try:
        reservation = site.submit(booking, selection)
    except BookingUncertain:
        try:
            try:
                reservation = site.find_reservation(booking, selection)
            except SessionExpired:
                if refresh is None:
                    raise
                reservation = refresh().find_reservation(booking, selection)
        except (LoginError, SiteError):
            reservation = None
        if reservation is None:
            notify("预约结果未知。请在「我的预约」中核对。")
            return 3
        notify("已在「我的预约」中核对该时段。")

    number = f" 预约编号 {reservation.number}" if reservation.number else ""
    notify(
        f"预约成功，{selection.room.name} "
        f"{booking.booking_date:%Y-%m-%d} "
        f"{booking.start_time:%H:%M}–{booking.end_time:%H:%M}。{number}"
    )
    return 0


def run_authenticated(
    credentials: Credentials,
    action: Callable[[StudyRoom, Callable[[], StudyRoom]], int],
    *,
    force_login: bool = False,
    notify: Callable[[str], None] = print,
) -> int:
    cached = None if force_login else load_session(SESSION_FILE, credentials.username)
    fresh: StudyRoom | None = None
    with ExitStack() as fresh_contexts, ExitStack() as cached_contexts:
        def refresh() -> StudyRoom:
            nonlocal fresh
            if fresh is not None:
                raise SessionExpired("重新登录后，预约系统仍未接受登录会话。")
            cached_contexts.close()
            if cached is not None:
                notify("缓存会话无法使用，正在重新登录。")
            portal_reads = PortalReads()
            page = fresh_contexts.enter_context(open_site(credentials, on_response=portal_reads.observe))
            session = read_portal_session(page)
            fresh = StudyRoom(page, portal_reads, session=session)
            try:
                save_session(SESSION_FILE, credentials.username, session)
            except OSError:
                message = "无法保存登录会话，请检查 .cache 目录的写入权限。"
                if force_login:
                    raise LoginError(message) from None
                notify(message)
            return fresh

        if cached is not None:
            try:
                request = cached_contexts.enter_context(open_cached_request(cached))
                site = StudyRoom(None, None, session=cached, request=request)
                return action(site, refresh)
            except (CachedSessionError, SessionExpired):
                if fresh is not None:
                    raise
        return action(refresh(), refresh)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="查询和预约华东师大门户空间")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="登录门户并更新本地会话缓存")
    listing = commands.add_parser("list", help="列出指定日期的全部空间及可用时段")
    scope = listing.add_mutually_exclusive_group()
    scope.add_argument("--groups", action="store_true", help="列出门户中的空间类别")
    scope.add_argument("--group", metavar="名称", help="按类别名称或关键词查询")
    commands.add_parser("book", help="在配置的开约时刻预约一个目标时段")
    args = parser.parse_args(argv)

    try:
        config = load_config(ENV_FILE, args.command, beijing_now().date())
        booking = config.booking
        if booking is not None:
            if beijing_now() >= booking.starts_at:
                raise ConfigError("目标使用时段已开始。")
            login_at = booking.release_at - LOGIN_LEAD
            if beijing_now() < login_at:
                print(f"将在北京时间 {login_at:%Y-%m-%d %H:%M:%S} 登录。", flush=True)
                wait_until(login_at)

        def run_command(site: StudyRoom, refresh: Callable[[], StudyRoom]) -> int:
            if args.command == "login":
                print("登录成功，已保存会话至 .cache/session.json。")
                return 0

            if booking is not None:
                site.prepare(booking)
                return make_booking(site, booking, refresh=refresh)

            if args.groups:
                for campus, label in site.list_groups():
                    print(f"{campus}\t{label}" if campus else label)
                return 0

            rooms = site.list_rooms(config.booking_date, group_name=args.group)
            print(f"北京时间 {config.booking_date:%Y-%m-%d}")
            if not rooms:
                print("该日期没有返回该类别的空间。")
            for room in rooms:
                slots = "、".join(f"{slot.start:%H:%M}–{slot.end:%H:%M}" for slot in room.slots)
                availability = "跨日时段请查看门户" if room.spans_days else slots or "无可用时段"
                print(f"{room.campus}\t{room.name}\tROOM_ID={room.room_id}\t{availability}")
            return 0

        return run_authenticated(config.credentials, run_command, force_login=args.command == "login")
    except ConfigError as exc:
        print(f"配置错误。{exc}", file=sys.stderr)
        return 2
    except (LoginError, SiteError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已停止。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
