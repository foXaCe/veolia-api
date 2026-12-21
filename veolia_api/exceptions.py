"""Custom exception classes for Veolia API errors."""

from __future__ import annotations


class VeoliaAPIError(Exception):
    """Base exception class for Veolia API errors."""


class VeoliaAPIInvalidCredentialsError(VeoliaAPIError):
    """Exception for missing or rejected credentials."""


class VeoliaAPITokenError(VeoliaAPIError):
    """Exception for access-token retrieval or validation failures."""


class VeoliaAPIChallengeError(VeoliaAPIError):
    """Cognito answered a sign-in with a challenge instead of tokens.

    Portals behind Cognito's adaptive authentication answer an unrecognised
    context with a challenge (``SMS_MFA`` in practice) rather than tokens.
    The code does not always travel by SMS: on accounts whose pool
    ``phone_number`` is an unverified placeholder, Veolia sends it by e-mail
    as a "suspicious activity" notice. Either way it can be answered with
    ``VeoliaAPI.respond_to_challenge`` while ``session`` is still valid
    (Cognito keeps a challenge session for at most 15 minutes). A refresh
    token remains the other way in.
    """

    def __init__(
        self,
        challenge_name: str,
        session: str | None = None,
        parameters: dict[str, str] | None = None,
    ) -> None:
        """Record which challenge Cognito demanded, and how to answer it."""
        self.challenge_name = challenge_name
        self.session = session
        self.parameters: dict[str, str] = dict(parameters or {})
        super().__init__(f"Cognito demanded the {challenge_name} challenge")


class VeoliaAPIChallengeCodeError(VeoliaAPIError):
    """The code given to answer a challenge was refused.

    ``expired`` tells a stale challenge session (the sign-in has to start
    over, which sends a new code) from a mistyped code (the same session can
    be answered again).
    """

    def __init__(self, message: str, *, expired: bool) -> None:
        """Record whether the challenge session itself has expired."""
        self.expired = expired
        super().__init__(message)


class VeoliaAPIConnectionError(VeoliaAPIError):
    """Exception for network-level failures (connection errors, timeouts)."""


class VeoliaAPIResponseError(VeoliaAPIError):
    """Exception for unexpected API response payloads."""


class VeoliaAPIGetDataError(VeoliaAPIError):
    """Exception for data-fetching failures."""


class VeoliaAPISetDataError(VeoliaAPIError):
    """Exception for data-writing failures."""


class VeoliaAPIRateLimitError(VeoliaAPIError):
    """Exception for HTTP 429 Too Many Requests."""
