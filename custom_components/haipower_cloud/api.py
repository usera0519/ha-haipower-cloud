"""API Client for Aohai Digital Power / HaiPower platform."""
import logging
import hashlib
import threading
import time
from urllib.parse import urlparse
import requests

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://eu.aohaidigitalpower.com"


class AohaiApiError(Exception):
    """Exception raised for errors in Aohai API."""


class AohaiAuthError(AohaiApiError):
    """Exception raised for authentication errors."""


class AohaiApiClient:
    """Client for communicating with eu.aohaidigitalpower.com."""

    def __init__(self, username, password, base_url=BASE_URL):
        self.username = username
        # If password is already an MD5 hex string (32 chars hex), keep it, otherwise compute MD5
        if len(password) == 32 and all(c in "0123456789abcdefABCDEF" for c in password):
            self.password_hash = password.lower()
        else:
            self.password_hash = hashlib.md5(password.encode("utf-8")).hexdigest()

        normalized_url = (base_url or BASE_URL).strip().rstrip("/")
        parsed_base = urlparse(normalized_url)
        if parsed_base.scheme.lower() != "https" or not parsed_base.netloc:
            normalized_url = BASE_URL
        else:
            normalized_url = f"https://{parsed_base.netloc}"

        self.base_url = normalized_url
        self._explicit_base_url = normalized_url != BASE_URL

        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{self.base_url}/"
        })
        self.user_id = None
        self.token = None
        self.token_expiry = 0
        self._auth_failed = False
        self._lock = threading.RLock()

    def close(self):
        """Close the underlying HTTP session."""
        with self._lock:
            self.session.close()

    def login(self):
        """Authenticate with the Aohai platform via /auth/appLogin."""
        with self._lock:
            _LOGGER.debug("Attempting login to HaiPower Cloud platform")
            self._auth_failed = False
            try:
                login_data = {
                    "userName": self.username,
                    "password": self.password_hash,
                }
                login_res = self.session.post(
                    f"{self.base_url}/auth/appLogin",
                    data=login_data,
                    timeout=15,
                )
                login_res.raise_for_status()
                resp_json = login_res.json()
                if not isinstance(resp_json, dict):
                    raise AohaiApiError("Unexpected non-object login response from server")

                if resp_json.get("code") != 200:
                    self.token = None
                    self.token_expiry = 0
                    self._auth_failed = True
                    raise AohaiAuthError(f"Login rejected: {resp_json.get('msg', 'Unknown error')}")

                user_data = resp_json.get("data")
                user_data = user_data if isinstance(user_data, dict) else {}
                host_val = user_data.get("host")
                if not self._explicit_base_url and isinstance(host_val, str) and host_val.startswith("https://"):
                    self.base_url = host_val.rstrip("/")
                    self.session.headers["Referer"] = f"{self.base_url}/"

                self.user_id = user_data.get("id")
                token = (
                    login_res.headers.get("auth_token")
                    or self.session.cookies.get("AUTH_USER_TOKEN")
                    or user_data.get("token")
                )
                if not token:
                    raise AohaiApiError("Authentication token missing in server response")

                self.token = token
                cookie_domain = urlparse(self.base_url).hostname or "eu.aohaidigitalpower.com"
                self.session.cookies.set("AUTH_USER_TOKEN", token, domain=cookie_domain, path="/")
                if self.user_id is not None:
                    self.session.headers["system_hid"] = str(self.user_id)

                # Refresh proactively after 5 hours; _request_json also refreshes on 401/501
                self.token_expiry = time.time() + (5 * 3600)
                self._auth_failed = False
                _LOGGER.info("Successfully logged into HaiPower Cloud")
                return True
            except (requests.RequestException, ValueError) as err:
                raise AohaiApiError(f"Network error during login: {err}") from err

    def _ensure_authenticated(self):
        """Ensure active login session, re-authenticating if needed."""
        with self._lock:
            if self._auth_failed:
                raise AohaiAuthError("Authentication previously failed; re-authentication required")
            if not self.token or time.time() >= self.token_expiry:
                self.login()

    def _request_json(self, method, url, error_context, **kwargs):
        """Execute an authenticated HTTP request with single 401/501 re-login retry."""
        with self._lock:
            self._ensure_authenticated()
            try:
                res = self.session.request(method, url, timeout=15, **kwargs)
                res.raise_for_status()
                data = res.json()
                if not isinstance(data, dict):
                    raise AohaiApiError(f"{error_context}: unexpected non-object JSON response")
                if data.get("code") in (401, 501):
                    # Token expired on server side; attempt a single re-login
                    self.token = None
                    self.token_expiry = 0
                    self.login()
                    res = self.session.request(method, url, timeout=15, **kwargs)
                    res.raise_for_status()
                    data = res.json()
                    if not isinstance(data, dict):
                        raise AohaiApiError(f"{error_context}: unexpected non-object JSON response")
                    if data.get("code") in (401, 501):
                        self.token = None
                        self.token_expiry = 0
                        self._auth_failed = True
                        raise AohaiAuthError(f"Authentication rejected after token refresh: {data.get('msg', 'Unauthorized')}")
                return data
            except (requests.RequestException, ValueError) as err:
                raise AohaiApiError(f"{error_context}: {err}") from err

    def get_devices(self):
        """Fetch list of associated devices."""
        url = f"{self.base_url}/view/device/list"
        data = self._request_json(
            "GET",
            url,
            "Failed to fetch devices",
            params={"id": 0, "offset": 0, "pageNum": 1, "pageSize": 20, "type": 0},
        )
        payload = data.get("data") if isinstance(data, dict) else None
        rows = payload.get("rows") if isinstance(payload, dict) else None
        return rows if isinstance(rows, list) else []

    def get_device_info(self, dsn):
        """Fetch real-time telemetry and state for a device (/view/data/deviceInfo)."""
        url = f"{self.base_url}/view/data/deviceInfo"
        data = self._request_json(
            "GET", url, f"Failed to fetch device info for {dsn}", params={"dsn": dsn}
        )
        payload = data.get("data") if isinstance(data, dict) else None
        return payload if isinstance(payload, dict) else {}

    def get_detailed_info(self, dsn):
        """Fetch detailed hardware and battery information (/view/device/info?sn=...)."""
        url = f"{self.base_url}/view/device/info"
        try:
            data = self._request_json(
                "GET", url, f"Failed to fetch detailed info for {dsn}", params={"sn": dsn}
            )
            if isinstance(data, dict) and data.get("code") == 200 and isinstance(data.get("data"), dict):
                return data["data"]
            return {}
        except AohaiAuthError:
            raise
        except AohaiApiError as err:
            _LOGGER.warning("Failed to fetch detailed info for %s: %s", dsn, err)
            return {}

    def get_params_info(self, dsn):
        """Fetch settings and configuration parameters for a device."""
        url = f"{self.base_url}/view/device/paramsInfo"
        data = self._request_json(
            "GET", url, f"Failed to fetch params info for {dsn}", params={"dsn": dsn}
        )
        payload = data.get("data") if isinstance(data, dict) else None
        return payload if isinstance(payload, dict) else {}

    def set_parameter(self, csn, dsn, addr, key_value_list):
        """Send setting commands to the inverter.

        Example: key_value_list = ['onOff=1'] or ['periodpower=2']
        """
        payload = {
            "csn": csn,
            "dsn": dsn,
            "addr": addr,
            "keyValue": key_value_list
        }
        url = f"{self.base_url}/view/hard/set"
        data = self._request_json("POST", url, f"Failed to set parameter for {dsn}", json=payload)

        if data.get("code") != 200:
            raise AohaiApiError(f"Command failed: {data.get('msg', 'Unknown error')}")

        _LOGGER.info("Parameter set successful for %s: %s", dsn, key_value_list)
        return True

    def set_one_register(self, csn, addr, register, value):
        """Set a single register on the inverter using form-urlencoded data.

        Used for special hardware calibration commands like CT Calibration (reg 96, val 1)
        and CT Detection (reg 96, val 2).
        """
        payload = {
            "csn": str(csn),
            "addr": int(addr),
            "register": int(register),
            "value": int(value),
        }
        url = f"{self.base_url}/view/hard/setOneRegister"
        data = self._request_json("POST", url, f"Failed to set register {register} for {csn}", data=payload)

        if data.get("code") != 200:
            raise AohaiApiError(f"Register command failed: {data.get('msg', 'Unknown error')}")

        _LOGGER.info("Set register %s=%s successful for CSN %s", register, value, csn)
        return True
