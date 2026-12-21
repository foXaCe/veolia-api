"""Veolia API client."""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast

import aiohttp
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .constants import (
    CONCURRENTS_TASKS,
    GET,
    LOGIN_URL,
    POST,
    TIMEOUT,
    TOKEN_EXPIRY_MARGIN,
    TYPE_FRONT,
    ConsumptionType,
)
from .exceptions import (
    VeoliaAPIChallengeCodeError,
    VeoliaAPIChallengeError,
    VeoliaAPIConnectionError,
    VeoliaAPIGetDataError,
    VeoliaAPIInvalidCredentialsError,
    VeoliaAPIRateLimitError,
    VeoliaAPIResponseError,
    VeoliaAPISetDataError,
    VeoliaAPITokenError,
)
from .model import AlertSettings, VeoliaAccountData
from .portals import get_portal

if TYPE_CHECKING:
    from collections.abc import Coroutine, Iterable, Iterator

_LOGGER = logging.getLogger(__name__)

# Keys whose values are personal account identifiers or credentials.
_REDACTED_KEYS: Final = frozenset(
    {
        "password",
        "contact_id",
        "tiers_id",
        "numero_compteur",
        "numero_pds",
        "numero-pds",
        "abo_id",
        "numero_client",
        "titulaire",
        "username",
        "refresh_token",
    },
)


def _redact_value(value: object) -> object:
    """Redact ``value`` recursively, descending into dicts and lists."""
    if isinstance(value, dict):
        return _redact(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def _redact(mapping: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``mapping`` with sensitive keys redacted, recursively."""
    return {
        key: "REDACTED" if key.lower() in _REDACTED_KEYS else _redact_value(value)
        for key, value in mapping.items()
    }


def _raise_first_exception(results: Iterable[object]) -> None:
    """Re-raise the first exception found in a ``gather`` result set.

    ``asyncio.gather(..., return_exceptions=True)`` waits for every awaitable
    to settle before returning, so no queued coroutine is discarded un-awaited
    (which would emit a "coroutine was never awaited" RuntimeWarning). This
    surfaces the first failure once all of them have settled.
    """
    for result in results:
        if isinstance(result, BaseException):
            raise result


def _raise_cognito_error(token_data: dict[str, Any], *, answering: bool) -> None:
    """Raise the exception matching a Cognito error body.

    ``answering`` marks a challenge answer, whose refusals are about the code
    or the challenge session rather than the credentials.
    """
    error_type = str(token_data.get("__type", "")).rsplit("#", 1)[-1]
    message = str(token_data.get("message", "Unknown error"))
    if answering:
        if error_type == "CodeMismatchException":
            raise VeoliaAPIChallengeCodeError(message, expired=False)
        if error_type in ("ExpiredCodeException", "NotAuthorizedException"):
            # Cognito reports a stale challenge session as
            # NotAuthorizedException ("Invalid session for the user").
            raise VeoliaAPIChallengeCodeError(message, expired=True)
    if error_type in ("NotAuthorizedException", "UserNotFoundException"):
        raise VeoliaAPIInvalidCredentialsError(
            token_data.get("message", "Invalid credentials"),
        )
    raise VeoliaAPITokenError("Token API call error: " + message)


# The ChallengeResponses key carrying the code, per answerable challenge.
_CHALLENGE_CODE_KEYS: Final[dict[str, str]] = {
    "SMS_MFA": "SMS_MFA_CODE",
    "EMAIL_OTP": "EMAIL_OTP_CODE",
    "SOFTWARE_TOKEN_MFA": "SOFTWARE_TOKEN_MFA_CODE",
}


class VeoliaAPI:
    """Veolia API client."""

    def __init__(
        self,
        username: str,
        password: str,
        session: aiohttp.ClientSession | None = None,
        portal_url: str | None = None,
        *,
        refresh_token: str | None = None,
    ) -> None:
        """Initialize the Veolia API client.

        Args:
            username: Veolia account email. Ignored, and may be empty, when
                ``refresh_token`` is given.
            password: Veolia account password. Ignored, and may be empty,
                when ``refresh_token`` is given.
            session: optional shared aiohttp session.
            portal_url: hostname of the Veolia portal to use (see
                ``VEOLIA_PORTALS``). Defaults to the national portal.
            refresh_token: Cognito refresh token, authenticating through
                ``REFRESH_TOKEN_AUTH`` instead of the username and password.
                Given together with them, it is tried first and the password
                takes over once it expires (see ``refresh_token``).
                The way in for a portal whose adaptive authentication answers
                password sign-ins with an unanswerable challenge — see
                ``VeoliaAPIChallengeError``. A bootstrap tool, not a lasting
                mode: see ``_get_access_token`` for why.

        """
        self.username = username
        self.password = password
        self._refresh_token = refresh_token
        # A client built on a refresh token alone has no password to fall
        # back on. One with a password renews through the refresh token it is
        # given, or the one its sign-in hands back, and falls back to the
        # password once that token expires.
        self._token_only = refresh_token is not None and not (username and password)
        portal = get_portal(portal_url)
        self._client_id = portal.client_id
        self._backend_url = portal.backend_url
        self.account_data = VeoliaAccountData()
        self._owns_session = session is None
        self._session: aiohttp.ClientSession | None = session
        # Serializes token checks: concurrent public calls hitting an expired
        # token would otherwise each run their own Cognito login in parallel.
        self._token_lock = asyncio.Lock()
        # Bumped on every successful token fetch. Requests capture it before
        # running; a rejected request only forces a re-login if no other
        # caller has re-authenticated since (single-flight, independent of
        # the token value itself).
        self._auth_generation = 0

    @property
    def session(self) -> aiohttp.ClientSession:
        """The aiohttp session, created lazily on first use.

        Lazy creation means the constructor works outside a running event
        loop; the session is only built inside a coroutine.
        """
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            )
        return self._session

    async def close(self) -> None:
        """Release the HTTP session if this client owns it.

        Resets the session reference so a closed client can be reused: the
        next request lazily creates a fresh session.
        """
        if (
            self._owns_session
            and self._session is not None
            and not self._session.closed
        ):
            await self._session.close()
        if self._owns_session:
            self._session = None

    @staticmethod
    def _log_request(
        url: str,
        method: str,
        params: dict[str, Any] | None,
        json_data: dict[str, Any] | None,
        headers: dict[str, str],
    ) -> None:
        """Debug-log a request with sensitive keys redacted (recursively).

        Headers carry the bearer token; the Cognito login body is never
        passed here at all (see ``_send_request_with_retry``).
        """
        safe_params = _redact(params) if params else {}

        safe_headers = {**headers}
        if "Authorization" in safe_headers:
            safe_headers["Authorization"] = "REDACTED"

        safe_json = _redact(json_data) if json_data is not None else None

        _LOGGER.debug(
            "Making %s request to %s with params: %s, headers: %s, json: %s",
            method,
            url,
            safe_params,
            safe_headers,
            safe_json,
        )

    async def _send_request(  # noqa: PLR0913
        self,
        url: str,
        method: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        login_json: dict[str, Any] | None = None,
        *,
        allow_reauth: bool = True,
    ) -> aiohttp.ClientResponse:
        """Send a request, recovering once from a rejected bearer token.

        The Veolia backend answers an expired or server-invalidated token with
        401 *or* 403 (see ``_send_request_with_retry``); both surface as
        ``VeoliaAPITokenError``. On the first such rejection this forces a
        single-flight re-authentication and retries the request once, so a
        session that goes stale between two refresh cycles heals itself instead
        of failing every cycle until Home Assistant restarts.

        Network failures are translated to ``VeoliaAPIConnectionError``.
        """
        auth_gen_before = self._auth_generation
        try:
            return await self._send_request_with_retry(
                url=url,
                method=method,
                params=params,
                json_data=json_data,
                login_json=login_json,
            )
        except VeoliaAPITokenError:
            # Do not recover a login call itself or a retry that already ran.
            # Requests issued *by* the re-login flow carry allow_reauth=False
            # (see _get_client_data), so they can never recurse back here.
            # Concurrent data requests rejected during an in-flight re-login
            # DO fall through: _reauthenticate serializes them on the token
            # lock and returns as soon as the token has been renewed, so they
            # simply retry with the fresh token instead of failing the cycle.
            if login_json is not None or not allow_reauth:
                raise
            _LOGGER.info(
                "Bearer token rejected by the API; re-authenticating and "
                "retrying the request once",
            )
            await self._reauthenticate(auth_gen_before)
            return await self._send_request(
                url,
                method,
                params=params,
                json_data=json_data,
                login_json=login_json,
                allow_reauth=False,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise VeoliaAPIConnectionError(
                f"Network error calling {url}: {err}",
            ) from err

    @retry(
        reraise=True,
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=1, min=1, max=16),
        retry=retry_if_exception_type((aiohttp.ClientError, VeoliaAPIRateLimitError)),
    )
    async def _send_request_with_retry(
        self,
        url: str,
        method: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        login_json: dict[str, Any] | None = None,
    ) -> aiohttp.ClientResponse:
        """Make an HTTP request with support for params, headers and JSON body.

        The Cognito credentials body travels through ``login_json``, a
        parameter fully separated from ``json_data`` so that raw credentials
        can never reach ``_log_request``, even by a wrong branch. A non-None
        ``login_json`` also switches the request to login mode (Cognito
        headers, 401 handled by the caller).
        """
        is_login = login_json is not None
        req_headers = {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/140.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
        }

        if self.account_data.access_token:
            req_headers["Authorization"] = f"Bearer {self.account_data.access_token}"

        if method == POST:
            req_headers["Content-Type"] = "application/json"

        # ``json_data`` never carries credentials (they travel via
        # ``login_json``, which is never logged); it is redacted key-by-key.
        self._log_request(url, method, params, json_data, req_headers)

        kwargs: dict[str, Any] = {
            "headers": req_headers,
            "allow_redirects": False,
            # Per-request timeout: the injected shared session (e.g. the Home
            # Assistant one) has no total timeout of its own.
            "timeout": aiohttp.ClientTimeout(total=TIMEOUT),
        }

        if params:
            kwargs["params"] = params

        if json_data is not None:
            req_headers["Content-Type"] = "application/json"
            kwargs["json"] = json_data

        if login_json is not None:
            req_headers["Content-Type"] = "application/x-amz-json-1.1"
            req_headers["x-amz-target"] = (
                "AWSCognitoIdentityProviderService.InitiateAuth"
                if "AuthFlow" in login_json
                else "AWSCognitoIdentityProviderService.RespondToAuthChallenge"
            )
            kwargs["json"] = login_json

        response = await self.session.request(method.upper(), url, **kwargs)
        _LOGGER.debug("Received response with status code %s", response.status)
        if response.status == HTTPStatus.TOO_MANY_REQUESTS:
            _LOGGER.warning(
                "Rate limit hit (HTTP 429) for %s %s, retrying...",
                method,
                url,
            )
            response.release()
            raise VeoliaAPIRateLimitError("HTTP 429 Too Many Requests")

        if not is_login and response.status in (
            HTTPStatus.UNAUTHORIZED,
            HTTPStatus.FORBIDDEN,
        ):
            # Veolia's data backend rejects a stale/invalidated bearer token
            # with 403 as often as 401; both mean "re-authenticate".
            response.release()
            raise VeoliaAPITokenError(
                f"Authentication rejected (HTTP {response.status})",
            )

        return response

    async def login(self) -> bool:
        """Login to the Veolia API.

        A client built with a refresh token holds no username or password, so
        the credential checks below are skipped for it: the token itself is
        the credential, and Cognito is the only judge of its validity.
        """
        _LOGGER.info("Logging in...")

        if not self._token_only:
            email_regex = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"
            if not self.username or not self.password:
                raise VeoliaAPIInvalidCredentialsError("Missing username or password")
            if not re.match(email_regex, self.username):
                raise VeoliaAPIInvalidCredentialsError("Invalid email format")
        _LOGGER.debug("Starting login process...")
        await self._get_access_token()
        await self._get_client_data()

        if self._account_data_complete():
            _LOGGER.info("Login successful")
            return True
        return False

    def _account_data_complete(self) -> bool:
        """Return whether discovery filled everything the client needs."""
        return bool(
            self.account_data.access_token
            and self.account_data.id_abonnement
            and self.account_data.numero_pds
            and self.account_data.contact_id
            and self.account_data.tiers_id
            and self.account_data.numero_compteur
            and self.account_data.date_debut_abonnement,
        )

    async def _check_token(self) -> None:
        """Ensure a valid access token, re-authenticating if needed.

        When the account has already been discovered, only the Cognito token
        is refreshed; the full login (with account discovery) runs otherwise.
        Serialized by ``_token_lock`` so concurrent callers never trigger
        duplicate logins: a caller that waited on the lock re-evaluates the
        freshly refreshed token and returns without a second login.
        """
        async with self._token_lock:
            if (
                self.account_data.access_token
                and datetime.now(UTC).timestamp()
                < self.account_data.token_expiration - TOKEN_EXPIRY_MARGIN
            ):
                return
            _LOGGER.debug("No access token or token expired")
            if (
                self.account_data.id_abonnement
                and self.account_data.numero_pds
                and self.account_data.date_debut_abonnement
            ):
                await self._get_access_token()
            else:
                await self.login()

    async def _reauthenticate(self, stale_generation: int) -> None:
        """Force a fresh login after the API rejected the bearer token.

        Serialized by ``_token_lock`` and guarded for single-flight: a caller
        whose request was rejected during an in-flight re-login waits on the
        lock, then finds ``_auth_generation`` already bumped past the
        generation its request ran under and returns without a second login —
        it just retries with the fresh token. Deadlock safety: every request
        issued while the lock is held is either login-mode (``login_json``)
        or carries ``allow_reauth=False`` (see ``_get_client_data``), so none
        can re-enter this method.
        """
        async with self._token_lock:
            if self._auth_generation != stale_generation:
                return
            _LOGGER.debug("Re-authenticating after bearer-token rejection")
            self.account_data.access_token = None
            self.account_data.token_expiration = 0
            await self.login()

    async def _get_access_token(self) -> None:
        """Request the access token, by refresh token or by password.

        ``REFRESH_TOKEN_AUTH`` is not a sign-in flow, so Cognito never
        risk-scores it and never answers it with a challenge: a token obtained
        once from a context it already trusts authenticates from any address.

        The refresh token carries its own validity, set on the app client and
        measured at one hour on the Toulouse Métropole pool, and this flow
        returns no new one — there is no rotation. So it is a way to reach an
        account whose password sign-in is challenged, not a lasting
        alternative to the password: a client built on a refresh token stops
        authenticating when that token expires. What makes the detour worth it
        is that Cognito's risk score warms up as an address keeps presenting
        valid tokens, after which the password is accepted again.

        A client built on a password keeps the refresh token each sign-in
        hands back and renews through it first: that spares the password
        sign-ins adaptive authentication would challenge again. Once the token
        expires, the password takes over.
        """
        if self._refresh_token is not None:
            try:
                await self._authenticate(
                    {
                        "ClientId": self._client_id,
                        "AuthFlow": "REFRESH_TOKEN_AUTH",
                        "AuthParameters": {"REFRESH_TOKEN": self._refresh_token},
                    },
                )
            except VeoliaAPIInvalidCredentialsError:
                if self._token_only:
                    raise
                # The kept refresh token expired: sign in with the password.
                _LOGGER.debug("Refresh token rejected, using the password")
                self._refresh_token = None
            else:
                return

        await self._authenticate(
            {
                "ClientId": self._client_id,
                "AuthFlow": "USER_PASSWORD_AUTH",
                "AuthParameters": {
                    "USERNAME": self.username,
                    "PASSWORD": self.password,
                },
            },
        )

    @property
    def refresh_token(self) -> str | None:
        """The Cognito refresh token the client currently renews through.

        Set after a password sign-in or an answered challenge, so a caller can
        keep it and build a later client without signing in again.
        """
        return self._refresh_token

    async def respond_to_challenge(
        self,
        challenge: VeoliaAPIChallengeError,
        code: str,
    ) -> bool:
        """Answer a sign-in challenge with the code Veolia sent, then log in.

        Returns what ``login`` would: whether account discovery completed.

        Raises:
            VeoliaAPIChallengeCodeError: the code was refused, or the
                challenge session expired (``expired``) and the sign-in has to
                start over.
            VeoliaAPIChallengeError: the challenge cannot be answered with a
                code, or Cognito followed up with another challenge.

        """
        response_key = _CHALLENGE_CODE_KEYS.get(challenge.challenge_name)
        if response_key is None or not challenge.session:
            raise VeoliaAPIChallengeError(
                challenge.challenge_name,
                challenge.session,
                challenge.parameters,
            )
        username = challenge.parameters.get("USER_ID_FOR_SRP") or self.username
        await self._authenticate(
            {
                "ClientId": self._client_id,
                "ChallengeName": challenge.challenge_name,
                "Session": challenge.session,
                "ChallengeResponses": {
                    "USERNAME": username,
                    response_key: code.strip(),
                },
            },
        )
        await self._get_client_data()
        if self._account_data_complete():
            _LOGGER.info("Login successful")
            return True
        return False

    async def _authenticate(self, payload: dict[str, Any]) -> None:
        """Run one Cognito call (sign-in or challenge answer) and keep the tokens.

        ``REFRESH_TOKEN_AUTH`` is not a sign-in flow, so Cognito never
        risk-scores it and never answers it with a challenge: a token obtained
        once from a context it already trusts authenticates from any address.
        """
        _LOGGER.debug("Requesting access token...")
        # _send_request sets an Authorization header as soon as an access
        # token is present: presenting the expired one to Cognito while asking
        # it for a new one makes no sense.
        self.account_data.access_token = None
        response = await self._send_request(
            url=LOGIN_URL,
            method=POST,
            login_json=payload,
        )

        try:
            token_data = await response.json(content_type="json")
        except (aiohttp.ContentTypeError, ValueError) as err:
            response.release()
            raise VeoliaAPITokenError(
                f"Unexpected Cognito response (HTTP {response.status})",
            ) from err

        if not isinstance(token_data, dict):
            # Empty body: aiohttp's json() returns None instead of raising.
            raise VeoliaAPITokenError(
                f"Empty Cognito response (HTTP {response.status})",
            )

        if response.status != HTTPStatus.OK:
            _raise_cognito_error(token_data, answering="ChallengeName" in payload)

        if challenge := token_data.get("ChallengeName"):
            # A 200 carrying a challenge instead of tokens is not a failure of
            # the credentials: it is adaptive authentication asking for a
            # second factor, which is reported for what it is.
            raise VeoliaAPIChallengeError(
                challenge,
                token_data.get("Session"),
                token_data.get("ChallengeParameters"),
            )

        authentication_result = token_data.get("AuthenticationResult")
        if not authentication_result:
            raise VeoliaAPITokenError("Authentication failed")

        self.account_data.access_token = authentication_result.get("AccessToken")
        if not self.account_data.access_token:
            raise VeoliaAPITokenError("Access token not found")

        if new_refresh := authentication_result.get("RefreshToken"):
            # Only sign-ins hand one back; REFRESH_TOKEN_AUTH keeps the old one.
            self._refresh_token = new_refresh

        expires_in = authentication_result.get("ExpiresIn")
        if not expires_in:
            _LOGGER.warning(
                "Cognito response has no ExpiresIn, assuming 3600 seconds",
            )
            expires_in = 3600
        self.account_data.token_expiration = (
            datetime.now(UTC) + timedelta(seconds=expires_in)
        ).timestamp()
        self._auth_generation += 1
        _LOGGER.debug("OK - Access token retrieved")

    async def _get_client_data(self) -> None:
        """Get the account data.

        Called from ``login()``, possibly inside ``_reauthenticate`` (which
        holds ``_token_lock``): both requests disable the token-rejection
        recovery so a 401/403 here surfaces immediately instead of recursing
        into another re-login (and deadlocking on the non-reentrant lock).
        """
        _LOGGER.debug("Fetching user & billing data...")
        url = f"{self._backend_url}/espace-client?type-front={TYPE_FRONT}"
        response = await self._send_request(url=url, method=GET, allow_reauth=False)
        if response.status != HTTPStatus.OK:
            response.release()
            raise VeoliaAPIGetDataError(
                f"call to= espace-client failed with http status= {response.status}",
            )

        userdata = await response.json()
        self._parse_espace_client(userdata)
        _LOGGER.debug("OK - Fetch done for user & billing data")

        # Facturation request
        url_facturation = f"{self._backend_url}/abonnements/{self.account_data.id_abonnement}/facturation"
        response_facturation = await self._send_request(
            url=url_facturation,
            method=GET,
            allow_reauth=False,
        )
        if response_facturation.status != HTTPStatus.OK:
            response_facturation.release()
            raise VeoliaAPIGetDataError(
                f"call to= facturation failed with http status= {response_facturation.status}",
            )

        facturation_data = await response_facturation.json()
        self._parse_facturation(facturation_data)
        _LOGGER.debug("OK - Billing data received")

    def _parse_espace_client(self, userdata: dict[str, Any]) -> None:
        """Extract subscription identifiers and contract details."""
        contacts = userdata.get("contacts") or []
        if not contacts:
            raise VeoliaAPIResponseError("No contact found in espace-client response")
        contact = contacts[0]
        tiers_list = contact.get("tiers") or []
        if not tiers_list:
            raise VeoliaAPIResponseError("No tiers found in espace-client response")
        tiers = tiers_list[0]
        abonnements = tiers.get("abonnements") or []
        if not abonnements:
            raise VeoliaAPIResponseError(
                "No subscription found in espace-client response",
            )
        abonnement = abonnements[0]

        raw_id_abonnement = abonnement.get("id_abonnement")
        self.account_data.id_abonnement = (
            str(raw_id_abonnement) if raw_id_abonnement is not None else None
        )
        self.account_data.tiers_id = tiers.get("id")
        self.account_data.contact_id = contact.get("id_contact")
        self.account_data.numero_compteur = abonnement.get("numero_compteur")
        if (
            not self.account_data.id_abonnement
            or not self.account_data.tiers_id
            or not self.account_data.contact_id
            or not self.account_data.numero_compteur
        ):
            raise VeoliaAPIResponseError("Some user data not found in the response")

        # Contract details (optional)
        self.account_data.adresse_de_branchement = abonnement.get(
            "adresse_de_branchement",
        )
        self.account_data.emplacement_compteur = abonnement.get("emplacement_compteur")
        self.account_data.libelle_contrat = abonnement.get("libelle_contrat")
        self.account_data.statut = abonnement.get("statut")

    def _parse_facturation(self, facturation_data: dict[str, Any]) -> None:
        """Extract billing fields and required billing identifiers."""
        self.account_data.numero_pds = facturation_data.get("numero_pds")
        self.account_data.solde = facturation_data.get("solde")
        self.account_data.dernier_index_releve = facturation_data.get(
            "dernier_index_releve",
        )
        self.account_data.date_index_releve = facturation_data.get("date_index_releve")
        self.account_data.mode_releve = facturation_data.get("mode_releve")
        self.account_data.mode_paiement = facturation_data.get("mode_paiement")
        self.account_data.numero_client = facturation_data.get("numero_client")
        self.account_data.titulaire = facturation_data.get("titulaire")
        self.account_data.marque = facturation_data.get("marque")
        if not self.account_data.numero_pds:
            raise VeoliaAPIResponseError("numero_pds not found in the response")

        self.account_data.date_debut_abonnement = facturation_data.get(
            "date_debut_abonnement",
        )
        if not self.account_data.date_debut_abonnement:
            raise VeoliaAPIResponseError(
                "date_debut_abonnement not found in the response",
            )

    async def _get_consumption_data(
        self,
        data_type: ConsumptionType,
        year: int,
        month: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get the water consumption data."""
        date_debut_str = self.account_data.date_debut_abonnement
        if not date_debut_str:
            raise VeoliaAPIGetDataError("Subscription start date unknown, login first")
        date_debut = datetime.strptime(date_debut_str, "%Y-%m-%d").replace(tzinfo=UTC)
        if month is not None:
            if month == 12:  # noqa: PLR2004
                period_end = datetime(year, 12, 31, tzinfo=UTC)
            else:
                period_end = datetime(year, month + 1, 1, tzinfo=UTC) - timedelta(
                    days=1,
                )
        else:
            period_end = datetime(year, 12, 31, tzinfo=UTC)

        if period_end < date_debut:
            _LOGGER.warning(
                "Requested data for %s-%s is entirely before subscription "
                "start date %s. Request aborted.",
                year,
                month,
                self.account_data.date_debut_abonnement,
            )
            return []

        params = {
            "annee": year,
            "numero-pds": self.account_data.numero_pds,
            "date-debut-abonnement": self.account_data.date_debut_abonnement,
        }

        if data_type == ConsumptionType.MONTHLY and month is not None:
            params["mois"] = month
            endpoint = "journalieres"
            _LOGGER.debug(
                "Fetching daily consumption data for : %s-%s",
                year,
                month,
            )
        elif data_type == ConsumptionType.YEARLY:
            endpoint = "mensuelles"
            _LOGGER.debug("Fetching monthly consumption data for year : %s", year)
        else:
            raise ValueError("Invalid data type or missing month for monthly data")

        url = f"{self._backend_url}/consommations/{self.account_data.id_abonnement}/{endpoint}"

        response = await self._send_request(
            url=url,
            method=GET,
            params=params,
        )
        if response.status != HTTPStatus.OK:
            response.release()
            raise VeoliaAPIGetDataError(
                f"call to= consommations failed with http status= {response.status}",
            )
        _LOGGER.debug("OK - Fetch done for %s-%s", year, month)
        return cast("list[dict[str, Any]]", await response.json())

    async def get_alerts_settings(self) -> AlertSettings:
        """Get the consumption alerts.

        Response example:
        {
            "seuils": {
                "journalier": {
                    "valeur": 100,
                    "unite": "L",
                    "moyen_contact": {
                        "souscrit_par_email": true,
                        "souscrit_par_mobile": true
                    }
                },
                "mensuel": {
                    "valeur": 5,
                    "unite": "M3",
                    "moyen_contact": {
                        "souscrit_par_email": true,
                        "souscrit_par_mobile": false
                    }
                }
            }
        }.
        """
        await self._check_token()

        _LOGGER.debug("Fetching alerts settings...")
        params = {
            "abo_id": self.account_data.id_abonnement,
        }
        url = f"{self._backend_url}/alertes/{self.account_data.numero_pds}"
        response = await self._send_request(
            url=url,
            method=GET,
            params=params,
        )

        if response.status == HTTPStatus.NO_CONTENT:
            _LOGGER.info("No alerts settings found")
            return AlertSettings(
                daily_enabled=False,
                daily_threshold=0,
                daily_notif_email=False,
                daily_notif_sms=False,
                monthly_enabled=False,
                monthly_threshold=0,
                monthly_notif_email=False,
                monthly_notif_sms=False,
            )

        if response.status == HTTPStatus.OK:
            data = await response.json()
            seuils = data.get("seuils", {})
            daily_alert = seuils.get("journalier") or {}
            daily_contact = daily_alert.get("moyen_contact") or {}
            monthly_alert = seuils.get("mensuel") or {}
            monthly_contact = monthly_alert.get("moyen_contact") or {}

            _LOGGER.debug("Alerts settings: %s", _redact(data))
            _LOGGER.debug("OK - Fetch done for alerts settings")

            return AlertSettings(
                daily_enabled=bool(daily_alert),
                daily_threshold=daily_alert.get("valeur", 0),
                daily_notif_email=bool(daily_contact.get("souscrit_par_email", False)),
                daily_notif_sms=bool(daily_contact.get("souscrit_par_mobile", False)),
                monthly_enabled=bool(monthly_alert),
                monthly_threshold=monthly_alert.get("valeur", 0),
                monthly_notif_email=bool(
                    monthly_contact.get("souscrit_par_email", False),
                ),
                monthly_notif_sms=bool(
                    monthly_contact.get("souscrit_par_mobile", False),
                ),
            )
        response.release()
        raise VeoliaAPIGetDataError(
            f"call to= alertes failed with http status= {response.status}",
        )

    async def _get_mensualisation_plan(self) -> dict[str, Any]:
        """Get the plan de mensualisation for the given abonnement ID."""
        _LOGGER.debug("Getting mensualisation plan...")
        url = f"{self._backend_url}/abonnements/{self.account_data.id_abonnement}/facturation/mensualisation/plan"

        try:
            response = await self._send_request(url=url, method=GET)
        except VeoliaAPITokenError:
            # Optional data: a persistent auth rejection here (the request layer
            # already re-authenticated and retried once) must not fail the whole
            # refresh — the mensualisation plan is simply skipped.
            _LOGGER.warning(
                "mensualisation/plan rejected after re-authentication; skipping",
            )
            return {}

        if response.status == HTTPStatus.NO_CONTENT:
            _LOGGER.info("No mensualisation plan found")
            return {}

        if response.status == HTTPStatus.OK:
            _LOGGER.debug("OK - Mensualisation plan received")
            return cast("dict[str, Any]", await response.json())

        _LOGGER.warning(
            "call to mensualisation/plan failed with HTTP status %s",
            response.status,
        )
        response.release()
        return {}

    @staticmethod
    def _iter_months(start_date: date, end_date: date) -> Iterator[tuple[int, int]]:
        """Yield (year, month) pairs covering [start_date, end_date]."""
        y, m = start_date.year, start_date.month
        while (y < end_date.year) or (y == end_date.year and m <= end_date.month):
            yield y, m
            if m == 12:  # noqa: PLR2004
                y, m = y + 1, 1
            else:
                m += 1

    async def fetch_all_data(self, start_date: date, end_date: date) -> None:
        """Fetch consumption for a date range and store in the dataclass.

        - monthly_consumption: list of yearly payloads for each covered year
        - daily_consumption: list of monthly payloads for each covered (year, month)
        """
        _LOGGER.info(
            "Fetching all data for range %s -> %s...",
            start_date,
            end_date,
        )
        await self._check_token()

        semaphore = asyncio.Semaphore(CONCURRENTS_TASKS)

        async def _sem_task(
            task_coro: Coroutine[Any, Any, list[dict[str, Any]]],
        ) -> list[dict[str, Any]]:
            """Acquire a slot, revalidate the token, then run the request.

            Long batches (initial multi-year backfill, network retries up to
            ~80 s per request) can outlive the 60 s expiry margin checked once
            upfront; the per-task re-check refreshes the token just-in-time and
            the lock in _check_token keeps concurrent refreshes single-flight.
            """
            async with semaphore:
                await self._check_token()
                return await task_coro

        years = list(range(start_date.year, end_date.year + 1))
        monthly_tasks = [
            _sem_task(self._get_consumption_data(ConsumptionType.YEARLY, y))
            for y in years
        ]
        daily_tasks = [
            _sem_task(self._get_consumption_data(ConsumptionType.MONTHLY, y, m))
            for (y, m) in self._iter_months(start_date, end_date)
        ]

        all_results = (
            await asyncio.gather(
                *monthly_tasks,
                *daily_tasks,
                return_exceptions=True,
            )
            if (monthly_tasks or daily_tasks)
            else []
        )
        # Await every request before surfacing a failure: aborting the gather
        # on the first exception would discard the semaphore-queued coroutines
        # un-awaited ("coroutine ... was never awaited" RuntimeWarning).
        _raise_first_exception(all_results)
        # Past _raise_first_exception every element is a payload list, never an
        # exception; cast so the type checker drops the BaseException union.
        monthly_results = cast(
            "list[list[dict[str, Any]]]",
            all_results[: len(monthly_tasks)],
        )
        daily_results = cast(
            "list[list[dict[str, Any]]]",
            all_results[len(monthly_tasks) :],
        )

        self.account_data.monthly_consumption = list(
            itertools.chain.from_iterable(monthly_results),
        )
        self.account_data.daily_consumption = list(
            itertools.chain.from_iterable(daily_results),
        )
        # Fetch other data with no historical — independent, run concurrently.
        plan_result, alerts_result = await asyncio.gather(
            self._get_mensualisation_plan(),
            self.get_alerts_settings(),
            return_exceptions=True,
        )
        _raise_first_exception((plan_result, alerts_result))
        self.account_data.billing_plan = cast("dict[str, Any]", plan_result)
        self.account_data.alert_settings = cast("AlertSettings", alerts_result)
        _LOGGER.info("OK - All data fetched for range")

    async def set_alerts_settings(self, alert_settings: AlertSettings) -> bool:
        """Set the consumption alerts."""
        await self._check_token()

        _LOGGER.debug("Setting alerts params...")
        url = f"{self._backend_url}/alertes/{self.account_data.numero_pds}"
        payload: dict[str, Any] = {}

        if alert_settings.daily_enabled:
            payload["alerte_journaliere"] = {
                "seuil": alert_settings.daily_threshold,
                "unite": "L",
                "souscrite": True,
                "contact_channel": {
                    "subscribed_by_email": alert_settings.daily_notif_email,
                    "subscribed_by_mobile": alert_settings.daily_notif_sms,
                },
            }

        if alert_settings.monthly_enabled:
            payload["alerte_mensuelle"] = {
                "seuil": alert_settings.monthly_threshold,
                "unite": "M3",
                "souscrite": True,
                "contact_channel": {
                    "subscribed_by_email": alert_settings.monthly_notif_email,
                    "subscribed_by_mobile": alert_settings.monthly_notif_sms,
                },
            }

        payload.update(
            {
                "contact_id": self.account_data.contact_id,
                "numero_compteur": self.account_data.numero_compteur,
                "tiers_id": self.account_data.tiers_id,
                "abo_id": self.account_data.id_abonnement,
                "type_front": TYPE_FRONT,
            },
        )

        response = await self._send_request(url=url, method=POST, json_data=payload)
        if response.status != HTTPStatus.NO_CONTENT:
            response.release()
            raise VeoliaAPISetDataError(
                f"Failed to set alerts settings with status code {response.status}, maybe alert are not supported on this account ?",
            )

        _LOGGER.debug("OK - Alerts settings set")
        return True
