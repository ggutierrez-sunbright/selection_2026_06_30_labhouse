"""the delivery HTTP client and its response check: one network POST, success or a typed failure.

delivery speaks in exceptions, not return codes, so the retry decorator can catch exactly the class it
should and let the rest through:

- success (200, incl. a dedupe hit) -> returns ``Accepted``.
- ``TransientDeliveryError`` -> 429 / 5xx / timeout / connection drop. worth retrying; the decorator
  catches this and only this. carries the network's ``Retry-After`` when it set one.
- ``PermanentDeliveryError`` -> 4xx the network will never accept (bad request / auth). retrying can't
  help, so the caller dead-letters it.

anything else that goes wrong (a bug, a broker blip) is not a delivery error and is not raised here;
it surfaces as whatever real exception it is, for the caller to requeue.
"""

import contextlib
from dataclasses import dataclass

import httpx
from pydantic import SecretStr


class DeliveryError(Exception):
    """a failed delivery attempt"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail  # for logs


class TransientDeliveryError(DeliveryError):
    """
    a delivery failure worth retrying (429 / 5xx / timeout / connection).
    the decorator catches this and only this retry_after is honored as the backoff delay when the network set it.
    """

    def __init__(self, detail: str, *, retry_after: float | None = None) -> None:
        super().__init__(detail)
        self.retry_after = retry_after


class PermanentDeliveryError(DeliveryError):
    """a delivery the network will never accept (bad request / auth). not retried; -> DLQ."""


@dataclass(frozen=True)
class Accepted:
    """a 200 from the network.

    duplicate is the mock's own signal
    it is informational only, we log it
    i don't think real networks provide this info in real time, though
    """

    duplicate: bool
    status: int = 200


# permanent 4xx: the request is wrong, not the moment. retrying the same payload can't help
# so park it in the dlq for a human. 401/403 = auth/token wrong; 400/422 = malformed body
_PERMANENT_STATUSES = frozenset({400, 401, 403, 422})

# transient: the network is momentarily failing. the same payload lands once it recovers
_TRANSIENT_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """parse a Retry-After header given as a delta-seconds integer (what the mock sends)"""
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        # HTTP also allows an HTTP-date here; we don't need it for the mock, so fall back to backoff.
        return None


def raise_for_status(response: httpx.Response) -> Accepted:
    """map a network response to Accepted or raise the matching DeliveryError"""
    status = response.status_code
    if status == 200:
        duplicate = False
        with contextlib.suppress(ValueError):
            # a 200 with an unreadable body is still an accept; we just can't claim a dedupe hit
            duplicate = bool(response.json().get("duplicate", False))
        return Accepted(duplicate=duplicate, status=status)
    if status in _TRANSIENT_STATUSES:
        raise TransientDeliveryError(f"transient {status}", retry_after=_retry_after_seconds(response))
    if status in _PERMANENT_STATUSES:
        raise PermanentDeliveryError(f"permanent {status}")
    # unknown status: an unlisted 4xx is our fault and won't self-heal (permanent); anything else, retry.
    if 400 <= status < 500:
        raise PermanentDeliveryError(f"unexpected client error {status}")
    raise TransientDeliveryError(f"unexpected status {status}")


class DeliveryClient:
    """POSTs rendered payloads to one network's /events endpoint with its bearer token

    owns a single httpx.AsyncClient (connection pool + keep-alive) for the worker's lifetime
    a timeout or transport failure is raised as TransientDeliveryError
    so every delivery failure (HTTP status or socket) reaches the caller as one exception hierarchy.
    """

    def __init__(self, api_base_url: str, auth_token: SecretStr, *, timeout: float = 10.0) -> None:
        self._url = api_base_url.rstrip("/") + "/events"
        self._headers = {"Authorization": f"Bearer {auth_token.get_secret_value()}"}
        self._client = httpx.AsyncClient(timeout=timeout)

    async def deliver(self, payload: dict[str, object]) -> Accepted:
        try:
            response = await self._client.post(self._url, json=payload, headers=self._headers)
        except httpx.TimeoutException as exc:
            raise TransientDeliveryError(f"timeout: {exc!r}") from exc
        except httpx.TransportError as exc:
            # connection refused / reset / DNS - the network is unreachable, retry once it's back
            raise TransientDeliveryError(f"transport error: {exc!r}") from exc
        return raise_for_status(response)

    async def aclose(self) -> None:
        await self._client.aclose()
