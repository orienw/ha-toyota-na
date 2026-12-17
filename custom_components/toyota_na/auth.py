import asyncio
import base64
import hashlib
import logging
import math
import secrets
import time
from copy import deepcopy
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp
import jwt

from .exceptions import LoginError, NotLoggedIn, TokenExpired
from .session import HTTP_TIMEOUT, request_session

_LOGGER = logging.getLogger(__name__)

SSO_PROVIDER_CHOICES = frozenset({"google", "facebook", "apple"})


class SsoAccountError(LoginError):
    """Raised when a Toyota account cannot sign in with a password."""


class PasswordHistoryError(LoginError):
    """Raised when Toyota rejects a previously used password."""


class OtpSessionError(LoginError):
    """Raised when a one-time password session expired or cannot be retried."""


def _choice_callback_choices(callback):
    """Return the login methods offered by a ForgeRock ChoiceCallback."""
    for output in callback.get("output", []):
        if output.get("name") == "choices" and isinstance(output.get("value"), list):
            return output["value"]
    return None


def _callback_prompt(callback):
    """Return the normalized prompt string for a ForgeRock callback."""
    return next(
        (
            str(output.get("value", "")).strip().casefold()
            for output in callback.get("output", [])
            if output.get("name") == "prompt"
        ),
        "",
    )


def _raise_if_unavailable(resp):
    """Raise Toyota's rate limits and server errors as HTTP errors, not as rejected sign-ins."""
    if resp.status == 429 or resp.status >= 500:
        resp.raise_for_status()


def _has_otp_callback(data):
    """Return whether a ForgeRock response still invites a one-time password."""
    return isinstance(data, dict) and any(
        isinstance(cb, dict)
        and cb.get("type") == "PasswordCallback"
        and _callback_prompt(cb) == "one time password"
        for cb in data.get("callbacks", [])
    )


class ToyotaOneAuth:
    """Authenticate a Toyota account and maintain its saved session."""

    ACCESS_TOKEN_URL = (
        "https://login.toyotadriverslogin.com/oauth2/realms/root/realms/tmna-native/access_token"
    )
    AUTHORIZE_URL = (
        "https://login.toyotadriverslogin.com/oauth2/realms/root/realms/tmna-native/authorize"
    )
    AUTHENTICATE_URL = (
        "https://login.toyotadriverslogin.com/json/realms/root/realms/tmna-native/authenticate"
    )

    def __init__(self, callback=None, initial_tokens=None, refresh_secs=300, session=None):
        self._callback = callback
        self._refresh_secs = refresh_secs
        self._session = session
        self._access_token = None
        self._refresh_token = None
        self._id_token = None
        self._guid = None
        self._expires_at = None
        self._updated_at = None
        self._device_id = None
        self._code_verifier = None
        self.otp_callbacks: dict | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._stopping = False
        if initial_tokens:
            try:
                self.set_tokens(initial_tokens)
            except KeyError, TypeError:
                pass

    async def get_access_token(self):
        await self.check_tokens()
        return self._access_token

    async def get_guid(self):
        await self.check_tokens()
        return self._guid

    async def get_id_info(self):
        await self.check_tokens()
        return jwt.decode(
            self._id_token,  # type: ignore[arg-type]
            algorithms=["RS256"],
            options={"verify_signature": False},
            audience="oneappsdkclient",
        )

    def get_tokens(self):
        return {
            "access_token": self._access_token,
            "refresh_token": self._refresh_token,
            "id_token": self._id_token,
            "expires_at": self._expires_at,
            "updated_at": self._updated_at,
            "guid": self._guid,
            "clock": "unix",
        }

    def set_tokens(self, tokens):
        (
            self._access_token,
            self._refresh_token,
            self._id_token,
            self._expires_at,
            self._updated_at,
            self._guid,
        ) = (
            tokens["access_token"],
            tokens["refresh_token"],
            tokens["id_token"],
            tokens["expires_at"],
            tokens["updated_at"],
            tokens["guid"],
        )
        if tokens.get("clock") != "unix":
            # Refresh once rather than guessing the old session's timezone.
            self._expires_at = self._updated_at = 0

    def get_device_id(self):
        if not self._device_id:
            self._device_id = self._generate_new_device_id()
        return self._device_id

    def set_device_id(self, device_id):
        self._device_id = device_id

    def _generate_new_device_id(self):
        return f"{secrets.randbits(256):030x}"

    async def stop_refreshes(self, timeout: float | None = None) -> None:
        """Let a pending refresh save its replacement token before the session closes."""
        self._stopping = True
        task = self._refresh_task
        if task is None or task.done():
            return
        _, pending = await asyncio.wait([task], timeout=timeout)
        if pending:
            _LOGGER.warning("Timed out waiting for Toyota token refresh during HA shutdown")
            task.cancel()

    def _refresh_finished(self, task: asyncio.Task[None]) -> None:
        if self._refresh_task is task:
            self._refresh_task = None
        # A failed refresh may have lost all its waiters to cancellation.
        if not task.cancelled():
            task.exception()

    async def check_tokens(self, *, rejected_token=None):
        """Share a refresh across callers and cap expiry margins at 10% of token lifetime."""
        task = self._refresh_task
        if task is None or task.done():
            if self._expires_at is None:
                raise NotLoggedIn("No Toyota session is saved. Sign in again.")
            now = time.time()
            if not (
                now >= self._expires_at
                or (rejected_token is not None and self._access_token == rejected_token)
                or self._refresh_secs == 0
                or (self._refresh_secs > 0 and now >= self._updated_at + self._refresh_secs)
                or (
                    self._refresh_secs < 0
                    and now
                    >= self._expires_at
                    - min(
                        -self._refresh_secs,
                        (self._expires_at - self._updated_at) / 10,
                    )
                )
            ):
                return
            if self._stopping:
                raise RuntimeError(
                    "Cannot refresh the Toyota session while the integration is stopping."
                )
            # Toyota can invalidate the old token before we receive the new one.
            # Cancelling a caller must leave this account's refresh running.
            task = self._refresh_task = asyncio.create_task(self.refresh_tokens(), eager_start=True)
            task.add_done_callback(self._refresh_finished)

        try:
            await asyncio.shield(task)
        except LoginError as err:
            raise TokenExpired(str(err)) from err

    def _extract_tokens(self, response):
        """Replace tokens atomically, retaining fields omitted during refresh."""
        access_token = response.get("access_token")
        refresh_token = response.get("refresh_token") or self._refresh_token
        id_token = response.get("id_token") or self._id_token
        try:
            lifetime = float(response["expires_in"])
        except (KeyError, TypeError, ValueError) as err:
            raise RuntimeError("Toyota returned an invalid token lifetime.") from err
        if (
            not all(
                isinstance(token, str) and token
                for token in (access_token, refresh_token, id_token)
            )
            or not math.isfinite(lifetime)
            or lifetime <= 0
        ):
            raise RuntimeError("Toyota returned an incomplete token response.")
        guid = jwt.decode(
            id_token,  # type: ignore[arg-type]
            algorithms=["RS256"],
            options={"verify_signature": False},
            audience="oneappsdkclient",
        )["sub"]
        now = time.time()
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._id_token = id_token
        self._guid = guid
        self._expires_at = now + lifetime
        self._updated_at = now
        if self._callback:
            try:
                self._callback(self.get_tokens())
            except Exception:
                _LOGGER.exception("Token persistence callback failed")

    async def authorize(self, username, password, otp=None):
        """
        Toyota ForgeRock auth flow.

        Handles both the legacy password-based flow and the newer passwordless
        OTP-only flow. The callback sequence varies, but this handles all known
        callback types:
          - NameCallback (username, ui_locales)
          - PasswordCallback (password, OTP)
          - HiddenValueCallback (devicePrint — pass through)
          - ChoiceCallback (login method selection)
          - ConfirmationCallback (OTP verify/resend)
          - TextOutputCallback (error messages)

        When otp=None and OTP is requested, saves callbacks and returns (caller
        should re-call with otp set).
        """
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            headers = {
                "Accept-API-Version": "resource=2.1, protocol=1.0",
                "Accept-Language": "en-US",
            }

            data = {}
            otp_brake = False
            otp_submitted = False
            password_submitted = False
            previous_callbacks = None
            terminal_error = OtpSessionError if otp is not None else LoginError
            if otp is not None:  # Retrieve callbacks if we have the otp code
                pending = getattr(self, "otp_callbacks", None)
                if not isinstance(pending, dict):
                    raise OtpSessionError("One-time password session expired.")
                data = deepcopy(pending)

            for _ in range(15):
                if "callbacks" in data:
                    for cb in data["callbacks"]:
                        cb_type = cb["type"]
                        _LOGGER.debug("Toyota authentication callback: %s", cb_type)
                        if cb_type in ("NameCallback", "PasswordCallback"):
                            prompt = _callback_prompt(cb)

                        if cb_type == "NameCallback":
                            if prompt in ("ui_locales", "ui locale"):
                                cb["input"][0]["value"] = "en-US"
                            elif prompt not in ("deviceprint", "mail"):
                                cb["input"][0]["value"] = username

                        elif cb_type == "PasswordCallback":
                            if prompt == "one time password":
                                if otp is None:
                                    otp_brake = True
                                    break
                                if otp_submitted:
                                    self.otp_callbacks = data
                                    raise LoginError("Toyota requested another one-time password.")
                                cb["input"][0]["value"] = otp
                                otp_submitted = True
                            else:
                                if password_submitted:
                                    raise terminal_error("Toyota did not accept the password.")
                                cb["input"][0]["value"] = password
                                password_submitted = True

                        elif cb_type == "ChoiceCallback":
                            # Local is the password option; its position is not fixed.
                            choices = _choice_callback_choices(cb) or []
                            labels = [str(choice).strip().lower() for choice in choices]
                            local = [i for i, label in enumerate(labels) if label == "local"]
                            other = [
                                i
                                for i, label in enumerate(labels)
                                if label not in SSO_PROVIDER_CHOICES
                            ]
                            if labels and not other:
                                _LOGGER.error(
                                    "Toyota account does not offer password sign-in, only: %s",
                                    ", ".join(map(str, choices)),
                                )
                                raise SsoAccountError()
                            cb["input"][0]["value"] = (local or other or [0])[0]

                        elif cb_type == "ConfirmationCallback":
                            # Verify OTP=0, Resend OTP=1
                            cb["input"][0]["value"] = 0

                        elif cb_type in ("HiddenValueCallback", "TextOutputCallback"):
                            pass  # devicePrint etc — pass through unchanged
                        else:
                            _LOGGER.error("Unsupported Toyota authentication callback: %s", cb_type)
                            raise terminal_error("Unsupported authentication challenge.")

                if otp_brake:
                    self.otp_callbacks = (
                        data  # Store callback to restart auth loop when we have the otp
                    )
                    _LOGGER.debug("Fetching otp...")
                    return data

                if "callbacks" in data:
                    if data["callbacks"] == previous_callbacks:
                        raise terminal_error("Toyota repeated an authentication challenge.")
                    previous_callbacks = deepcopy(data["callbacks"])

                async with session.post(
                    f"{ToyotaOneAuth.AUTHENTICATE_URL}", json=data, headers=headers
                ) as resp:
                    if otp_submitted:
                        # Drop the code's challenge on any answer, even an error page.
                        # Only a new code prompt brings one back.
                        self.otp_callbacks = None
                    if resp.status != 200:
                        _LOGGER.info("Toyota authentication failed with HTTP %s", resp.status)
                        _raise_if_unavailable(resp)
                        stage = (
                            "after the password was sent"
                            if password_submitted
                            else "after the verification code was sent"
                            if otp_submitted
                            else "before the password was sent"
                        )
                        raise terminal_error(
                            f"Toyota authentication failed with HTTP {resp.status} {stage}."
                        )
                    data = await resp.json()
                    for cb in data.get("callbacks", []):
                        if cb["type"] != "TextOutputCallback":
                            continue
                        outputs = {
                            output.get("name"): output.get("value")
                            for output in cb.get("output", [])
                        }
                        message = str(outputs.get("message") or "").strip()
                        if (
                            str(outputs.get("messageType", "")).strip() != "2"
                            and message.casefold() != "invalid otp"
                        ):
                            continue
                        _LOGGER.error(
                            "Toyota rejected the authentication challenge: %s",
                            message or "unspecified error",
                        )
                        if message.casefold() == "password_history_failure":
                            raise PasswordHistoryError()
                        if _has_otp_callback(data):
                            # Toyota asks for the code again, so it can be retried.
                            self.otp_callbacks = data
                            raise LoginError("Toyota rejected the authentication challenge.")
                        raise terminal_error("Toyota rejected the authentication challenge.")
                    if otp_submitted and not _has_otp_callback(data):
                        # Toyota accepted the code, so a later failure is a sign-in failure.
                        terminal_error = LoginError
                    if "tokenId" in data:
                        break
                    if not any(cb.get("input") for cb in data.get("callbacks", [])):
                        raise terminal_error(
                            "Toyota returned no actionable authentication challenge."
                        )

            if "tokenId" not in data:
                _LOGGER.error("Toyota login did not complete its authentication challenge")
                raise terminal_error("Toyota login did not complete its authentication challenge.")
            headers["Cookie"] = f"iPlanetDirectoryPro={data['tokenId']}"
            self._code_verifier = secrets.token_urlsafe(64)
            challenge = (
                base64.urlsafe_b64encode(
                    hashlib.sha256(self._code_verifier.encode("ascii")).digest()
                )
                .rstrip(b"=")
                .decode("ascii")
            )
            auth_params = {
                "client_id": "oneappsdkclient",
                "scope": "openid profile write",
                "response_type": "code",
                "redirect_uri": "com.toyota.oneapp:/oauth2Callback",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
            AUTHORIZE_URL_QS = f"{ToyotaOneAuth.AUTHORIZE_URL}?{urlencode(auth_params)}"
            async with session.get(
                AUTHORIZE_URL_QS, headers=headers, allow_redirects=False
            ) as resp:
                if resp.status not in (301, 302, 303, 307, 308):
                    _raise_if_unavailable(resp)
                    _LOGGER.error("Toyota authentication request failed with HTTP %s", resp.status)
                    raise terminal_error(
                        f"Toyota authentication request failed with HTTP {resp.status}."
                    )
                try:
                    redirect = urlparse(resp.headers.get("Location", ""))
                except ValueError as err:
                    raise terminal_error(
                        "Toyota returned an invalid authentication redirect."
                    ) from err
                if (
                    redirect._replace(query="", fragment="").geturl() != auth_params["redirect_uri"]
                    or redirect.fragment
                ):
                    raise terminal_error("Toyota returned an unexpected authentication redirect.")
                query = parse_qs(redirect.query, keep_blank_values=True)
                codes = query.get("code", [])
                if "error" in query or len(codes) != 1 or not codes[0].strip():
                    raise terminal_error(
                        "Toyota authentication redirect did not contain a valid code."
                    )
                return codes[0]

    async def request_tokens(self, code):
        verifier = getattr(self, "_code_verifier", None)
        if not verifier:
            raise LoginError("Start a new login before exchanging an authorization code.")
        data = {
            "client_id": "oneappsdkclient",
            "redirect_uri": "com.toyota.oneapp:/oauth2Callback",
            "grant_type": "authorization_code",
            "code_verifier": verifier,
            "code": code,
        }
        async with request_session(getattr(self, "_session", None)) as (session, shared):
            post_kwargs = {"timeout": HTTP_TIMEOUT} if shared else {}
            async with session.post(
                ToyotaOneAuth.ACCESS_TOKEN_URL, data=data, **post_kwargs
            ) as resp:
                if resp.status != 200:
                    _raise_if_unavailable(resp)
                    raise LoginError(f"Toyota token request failed with HTTP {resp.status}.")
                self._extract_tokens(await resp.json())
                self._code_verifier = None

    async def refresh_tokens(self):
        data = {
            "client_id": "oneappsdkclient",
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
        }
        async with request_session(getattr(self, "_session", None)) as (session, shared):
            post_kwargs = {"timeout": HTTP_TIMEOUT} if shared else {}
            async with session.post(
                ToyotaOneAuth.ACCESS_TOKEN_URL, data=data, **post_kwargs
            ) as resp:
                if resp.status in (400, 401):
                    try:
                        error = await resp.json(content_type=None)
                    except ValueError:
                        error = None
                    if isinstance(error, dict) and error.get("error") == "invalid_grant":
                        raise LoginError("Toyota rejected the saved session. Sign in again.")
                resp.raise_for_status()
                self._extract_tokens(await resp.json())
