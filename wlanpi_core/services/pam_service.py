"""PAM authentication and local account checks for the WebUI login path."""

import grp
import hashlib
import os
import pwd
import random
import time

from fastapi import HTTPException

from wlanpi_core.core.logging import get_logger
from wlanpi_core.schemas.auth import PAMAccountResponse

log = get_logger(__name__)

PAM_SERVICE = "wlanpi-webui"

# linux-pam return codes; pamela does not export them.
_PAM_AUTH_DENIED = frozenset(
    {
        6,  # PAM_PERM_DENIED
        7,  # PAM_AUTH_ERR
        9,  # PAM_AUTHINFO_UNAVAIL
        10,  # PAM_USER_UNKNOWN
        11,  # PAM_MAXTRIES
        13,  # PAM_ACCT_EXPIRED
        20,  # PAM_AUTHTOK_ERR (weak new password)
        21,  # PAM_AUTHTOK_RECOVERY_ERR
        22,  # PAM_AUTHTOK_LOCK_BUSY
        23,  # PAM_AUTHTOK_DISABLE_AGING
        24,  # PAM_TRY_AGAIN
    }
)
_PAM_EXPIRED = frozenset({12, 27})  # PAM_NEW_AUTHTOK_REQD / PAM_AUTHTOK_EXPIRED
_PAM_AUTHTOK_ERR = 20
# pam_unix's base delay after a wrong password. ponytail: fixed; re-measure if pam_unix changes.
_PAM_FAIL_DELAY = 2.0
_RNG = random.SystemRandom()
# linux-pam flag; pamela does not export it. See _pam_change_password.
_PAM_CHANGE_EXPIRED_AUTHTOK = 0x0020


def _pam_authenticate(username: str, password: str) -> int:
    """Run pamela.authenticate, returning the PAM return code (0 = success)."""
    import pamela  # lazy: keeps core importable without pamela installed

    try:
        pamela.authenticate(username, password, service=PAM_SERVICE)
        return 0
    except pamela.PAMError as exc:
        return exc.errno


def _pam_change_password(
    username: str, current_password: str, new_password: str
) -> int:
    """Change an expired password through PAM, returning the PAM return code.

    Not pamela.change_password: that calls pam_chauthtok with no flags, and
    pam_unix then treats root as an administrator setting any password, which
    skips the password policy entirely. The conversation answers the current
    password prompt, then the new password twice.
    """
    import pamela

    conv = pamela.new_simple_password_conv(
        (current_password, new_password, new_password), "utf-8"
    )
    try:
        handle = pamela.pam_start(PAM_SERVICE, username, conv_func=conv)
        pamela.pam_end(
            handle, pamela.PAM_CHAUTHTOK(handle, _PAM_CHANGE_EXPIRED_AUTHTOK)
        )
        return 0
    except pamela.PAMError as exc:
        return exc.errno


def _is_administrator(username: str) -> bool:
    """Return whether username is in the sudo group; fails closed on errors."""
    try:
        gid = pwd.getpwnam(username).pw_gid
        sudo_gid = grp.getgrnam("sudo").gr_gid
    except (KeyError, ValueError):  # ValueError: embedded NUL
        return False
    return sudo_gid in os.getgrouplist(username, gid)


def _account_status(username: str) -> PAMAccountResponse:
    """Check sudo membership and the /etc/shadow entry; fails closed.

    spwd left the stdlib in Python 3.13, so the file is parsed here. A missing,
    unreadable or malformed entry is inactive with no fingerprint: glibc skips
    malformed lines, so PAM refuses that account too.
    """
    password_hash: str | None = None
    expire = -1
    try:
        with open("/etc/shadow", encoding="utf-8") as shadow:
            for line in shadow:
                # name:passwd:lastchg:min:max:warn:inactive:expire:reserved
                fields = line.rstrip("\n").split(":")
                if fields[0] == username and len(fields) == 9:
                    expire = int(fields[7] or -1)
                    password_hash = fields[1]
                    break
    except (OSError, ValueError):  # ValueError: undecodable or malformed entry
        log.warning("Cannot read the account's /etc/shadow entry")
    if password_hash is None:
        return PAMAccountResponse(active=False, password_fingerprint=None)
    # pam_unix's test: whole days since the epoch (UTC); -1 never expires.
    expired = expire != -1 and expire <= int(time.time() // 86400)
    locked = password_hash.startswith(("!", "*"))
    return PAMAccountResponse(
        active=not locked and not expired and _is_administrator(username),
        password_fingerprint=hashlib.sha256(password_hash.encode()).hexdigest()[:16],
    )


def _fail_delay() -> float:
    """Return a failure delay drawn the way libpam draws pam_unix's.

    pam_delay.c: base times 0.5 plus the mean of three uniform draws, so 0.5x
    to 1.5x, peaked at 1x. A fixed sleep would stand out after a few repeated
    guesses.
    """
    return _PAM_FAIL_DELAY * (0.5 + sum(_RNG.random() for _ in range(3)) / 3)


def _status_from_code(code: int) -> str:
    """Map a PAM return code to an API status; infra errors become 503."""
    if code == 0:
        return "success"
    if code in _PAM_EXPIRED:
        return "password_change_required"
    if code in _PAM_AUTH_DENIED:
        return "failure"
    log.warning("PAM returned unexpected code %s", code)
    raise HTTPException(status_code=503, detail="Authentication service unavailable")
