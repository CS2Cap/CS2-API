"""Steam authentication and app info retrieval."""
import logging
from base64 import b64decode
from time import sleep

import steam.guard
from gevent.timeout import Timeout as GeventTimeout
from steam.client import SteamClient
from steam.enums import EResult
from steam.webauth import WebAuth

logger = logging.getLogger(__name__)

APP_ID = 730
DEPOT_ID = 2347770
PRODUCT_INFO_TIMEOUT_SECONDS = 60
PRODUCT_INFO_MAX_ATTEMPTS = 3
PRODUCT_INFO_RETRY_DELAY_SECONDS = 5
# Hard cap on one connect + logon + product-info attempt. The library's own
# connect loop retries forever and its sockets have no connect timeout, so
# without this a dead CM server stalls the job for minutes per address.
ATTEMPT_TIMEOUT_SECONDS = 90
LOGIN_TIMEOUT_SECONDS = 90


class SteamConnectTimeoutError(RuntimeError):
    """Raised when connecting and logging on to Steam takes too long."""


class SteamLoginError(RuntimeError):
    """Raised when the authenticated Steam logon is rejected."""

    def __init__(self, result: EResult):
        self.result = result
        super().__init__(f"Steam login failed: {result.name} ({result.value})")


def _new_client() -> SteamClient:
    # Valve's CM directory only lists websocket servers now. The TCP
    # (netfilter) addresses the library falls back to no longer accept
    # connections, and each attempt hangs until the OS SYN timeout (~2 min).
    return SteamClient(protocol=SteamClient.PROTOCOL_WEBSOCKET)


def login(username: str, password: str, shared_secret: str | None = None) -> SteamClient:
    """Log into Steam with the token-based flow."""
    two_factor_code = None
    if shared_secret:
        two_factor_code = steam.guard.generate_twofactor_code(b64decode(shared_secret))

    web = WebAuth(username, password)
    web.login(code=two_factor_code)

    client = _new_client()
    try:
        with GeventTimeout(LOGIN_TIMEOUT_SECONDS):
            result = client.login(username, access_token=web.refresh_token)
    except GeventTimeout as exc:
        _safe_logout(client)
        raise SteamConnectTimeoutError(
            f"Steam logon did not complete within {LOGIN_TIMEOUT_SECONDS}s"
        ) from exc

    if result != EResult.OK:
        _safe_logout(client)
        raise SteamLoginError(EResult(result))

    return client


def _anonymous_logon(client: SteamClient) -> None:
    result = client.anonymous_login()
    if result != EResult.OK:
        raise SteamLoginError(EResult(result))


def anonymous_login() -> SteamClient:
    client = _new_client()
    try:
        _anonymous_logon(client)
    except BaseException:
        _safe_logout(client)
        raise
    return client


def _safe_logout(client: SteamClient) -> None:
    try:
        client.logout()
        # logout() is a no-op when the logon never succeeded, which leaves
        # the socket open; disconnect so a retry starts from a clean slate.
        client.disconnect()
    except Exception:
        logger.warning("Failed to log out of Steam", exc_info=True)


def _fetch_manifest_id(client: SteamClient) -> str:
    info = client.get_product_info(
        apps=[APP_ID],
        timeout=PRODUCT_INFO_TIMEOUT_SECONDS,
        auto_access_tokens=False,
    )
    depots = info["apps"][APP_ID]["depots"]
    manifest_id = depots[str(DEPOT_ID)]["manifests"]["public"]["gid"]
    return str(manifest_id)


def get_latest_manifest_id() -> str:
    """Read the public CS2 manifest GID using a fresh anonymous client.

    Each attempt connects, logs on and fetches product info under one
    ATTEMPT_TIMEOUT_SECONDS deadline, with a new client per attempt.
    """
    last_error: BaseException | None = None

    for attempt in range(1, PRODUCT_INFO_MAX_ATTEMPTS + 1):
        # Created outside the deadline so a timed-out logon can still be torn down.
        client = _new_client()
        try:
            with GeventTimeout(ATTEMPT_TIMEOUT_SECONDS):
                _anonymous_logon(client)
                return _fetch_manifest_id(client)
        except (GeventTimeout, SteamLoginError) as exc:
            last_error = exc
            reason = (
                f"logon failed ({exc.result.name})"
                if isinstance(exc, SteamLoginError)
                else "timed out"
            )
            if attempt < PRODUCT_INFO_MAX_ATTEMPTS:
                print(
                    f"Steam product info {reason} "
                    f"(attempt {attempt}/{PRODUCT_INFO_MAX_ATTEMPTS}), reconnecting..."
                )
        finally:
            _safe_logout(client)

        if attempt < PRODUCT_INFO_MAX_ATTEMPTS:
            sleep(PRODUCT_INFO_RETRY_DELAY_SECONDS)

    raise RuntimeError(
        "Failed to fetch Steam product info after "
        f"{PRODUCT_INFO_MAX_ATTEMPTS} attempts"
    ) from last_error
