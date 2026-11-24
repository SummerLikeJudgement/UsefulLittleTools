"""Store the portal session between CLI runs."""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from auth import PortalSession


def _account_key(username: str) -> str:
    return sha256(username.encode("utf-8")).hexdigest()


def load_session(path: Path, username: str) -> PortalSession | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    if data.get("account_key") != _account_key(username):
        return None
    account, token, cookies = (data.get(key) for key in ("account", "token", "cookies"))
    if type(account) not in (int, str) or not account or not isinstance(token, str) or not token:
        return None
    if not isinstance(cookies, list) or any(not isinstance(cookie, dict) for cookie in cookies):
        return None
    return PortalSession(account=account, token=token, cookies=cookies)


def save_session(path: Path, username: str, session: PortalSession) -> None:
    data = {
        "version": 1,
        "account_key": _account_key(username),
        "account": session.account,
        "token": session.token,
        "cookies": session.cookies,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary_path = Path(file.name)
            json.dump(data, file, ensure_ascii=False)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
