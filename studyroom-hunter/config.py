from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from dotenv import dotenv_values


BEIJING = timezone(timedelta(hours=8))


class ConfigError(ValueError):
    """The local configuration is missing or invalid."""


@dataclass(frozen=True)
class Credentials:
    username: str = field(repr=False)
    password: str = field(repr=False)


@dataclass(frozen=True)
class Booking:
    room_id: str
    booking_date: date
    start_time: time
    end_time: time
    release_at: datetime
    purpose: str | None = None
    participant_ids: tuple[str, ...] = field(default=(), repr=False)
    memo: str | None = None

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.booking_date, self.start_time, tzinfo=BEIJING)


@dataclass(frozen=True)
class Config:
    credentials: Credentials
    booking_date: date
    booking: Booking | None = None


def _required(values: Mapping[str, str | None], name: str) -> str:
    value = values.get(name)
    if value is None or not value.strip():
        raise ConfigError(f"请在 .env 中填写 {name}。")
    return value


def _booking_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
    except ValueError:
        raise ConfigError("BOOKING_DATE 必须是 YYYY-MM-DD 格式的有效日期。") from None
    return parsed


def _slot_time(value: str, name: str) -> time:
    try:
        parsed = time.fromisoformat(value)
        if parsed.tzinfo is not None or parsed.isoformat(timespec="minutes") != value:
            raise ValueError
    except ValueError:
        raise ConfigError(f"{name} 必须是 HH:MM 格式的北京时间。") from None
    return parsed


def _release_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None or parsed.isoformat(sep=" ", timespec="seconds") != value:
            raise ValueError
    except ValueError:
        raise ConfigError("RELEASE_AT 必须是 YYYY-MM-DD HH:MM:SS 格式的北京时间。") from None
    return parsed.replace(tzinfo=BEIJING)


def load_config(env_file: Path, command: str, today: date) -> Config:
    if command not in {"login", "list", "book"}:
        raise ConfigError("配置加载支持 login、list 或 book 命令。")
    try:
        with env_file.open(encoding="utf-8-sig") as stream:
            values = dotenv_values(stream=stream, interpolate=False)
    except FileNotFoundError:
        raise ConfigError("缺少 .env，请复制 .env.example 后填写。") from None
    except (OSError, UnicodeError):
        raise ConfigError("无法读取 .env，请检查文件权限和 UTF-8 编码。") from None

    username = _required(values, "ECNU_USERNAME").strip()
    password = values.get("ECNU_PASSWORD")
    if not password:
        raise ConfigError("请在 .env 中填写 ECNU_PASSWORD。")
    credentials = Credentials(username, password)
    if command == "login":
        return Config(credentials, today)
    if command == "list":
        raw_date = (values.get("BOOKING_DATE") or "").strip()
        booking_date = _booking_date(raw_date) if raw_date else today
        return Config(credentials, booking_date)

    booking_date = _booking_date(_required(values, "BOOKING_DATE").strip())
    if booking_date < today:
        raise ConfigError("BOOKING_DATE 已经过期。")

    raw_participants = (values.get("PARTICIPANT_IDS") or "").strip()
    participant_ids = ()
    if raw_participants:
        participant_ids = tuple(value.strip() for value in raw_participants.split(","))
        if "" in participant_ids:
            raise ConfigError("PARTICIPANT_IDS 请用逗号分隔学号或工号。")
        participant_ids = tuple(dict.fromkeys(participant_ids))
    booking = Booking(
        room_id=_required(values, "ROOM_ID").strip(),
        booking_date=booking_date,
        start_time=_slot_time(_required(values, "START_TIME").strip(), "START_TIME"),
        end_time=_slot_time(_required(values, "END_TIME").strip(), "END_TIME"),
        release_at=_release_time(_required(values, "RELEASE_AT").strip()),
        purpose=(values.get("BOOKING_PURPOSE") or "").strip() or None,
        participant_ids=participant_ids,
        memo=(values.get("BOOKING_MEMO") or "").strip() or None,
    )
    if booking.end_time <= booking.start_time:
        raise ConfigError("END_TIME 必须晚于同一天的 START_TIME。")
    if booking.release_at >= booking.starts_at:
        raise ConfigError("RELEASE_AT 必须早于预约使用时段的开始时间。")
    return Config(credentials, booking_date, booking)
