"""Minimal client for the Trust Smart Home / KlikAanKlikUit ICS-2000 cloud.

The request formats, AES scheme and the 43-byte command frame are adapted
from ics_2000_python (Apache-2.0, https://github.com/zefanjajobse/ics_2000_python)
and match what the official Trust Smart Home app sends:
an action is {"module"|"group"|"scene": {"id", "function", "value"}}, and
group actions also carry "update_group_members": true.

Everything here is blocking; call it from an executor.
"""
from __future__ import annotations

import base64
import json
import logging
import random
import re
import socket
import threading
import time
from typing import Any

import requests
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

API_URL = "https://trustsmartcloud2.com/ics2000_api"
LOCAL_PORT = 2012
FRAME_MAGIC = 653213
# MessageType values from the app
MSG_CONTROL_ENTITY = 128
MSG_ANNOUNCEMENT = 3  # the app's LAN discovery broadcast
MSG_GET_DEVICE_INFO = 16
MSG_REMOTE_REBOOT = 180
MSG_UPDATE_USER_SETTINGS = 17
MSG_GET_USER_SETTINGS = 18
MSG_GET_ENTITY_STATUS = 132  # not used by the app itself (it reads statuses from the cloud)
MSG_ACKNOWLEDGE = 252
MSG_NOT_ACKNOWLEDGE = 253
BUSY_ERRORS = (17, 18, 19, 20)  # MessageError BUSY, BUSY_SYNCING, BUSY_PAIRING, BUSY_SCANNING
BUSY_RETRIES = 20  # as the app's local transport
# Commands wait longer for a busy hub (about 3 s) before going through the
# cloud, which takes seconds to tens of seconds (measured)
COMMAND_BUSY_RETRIES = 60
LOCAL_STATUS_BUDGET = 2.0  # seconds per poll for statuses asked from the hub
STATUS_TIMEOUT = 0.5  # seconds to wait for a status answer (it takes about 0.1 s)
PROBE_WAIT = 3.0  # seconds the diagnostics probe waits for one answer
PROBE_SETTLE = 1.5  # pause between the probe's acknowledgement test runs
VERSIONS_LEN = 16  # header bytes 13-28: global, settings, ... scene data versions
LED_STATES = ("on", "off", "disco")  # Settings "led" (LedsState)
# Hub settings (Settings / pj4 JSON names)
SETTING_FW_UPDATE_DISABLED = "disable_fw_update_check"  # 1 = no automatic firmware updates
SETTING_ZIGBEE_CHANNEL = "zigbee_channel"
SETTING_LOCAL_ONLY = "local_communication_only"  # app: "force local communication"
ENTITY_KINDS = ("module", "group", "scene", "scenario")  # scenario = app rule


class TrustApiError(Exception):
    """Generic communication error."""


class TrustAuthError(TrustApiError):
    """Wrong e-mail or password."""


# The cloud API takes the credentials as request parameters, so a failed
# request's error text (which contains the URL) can include them. Never let
# that reach the log or the UI.
_SECRET_PARAMS = re.compile(
    r"((?:password_hash|password|email|mac|command|aes_key)=)[^&\s'\")]*", re.IGNORECASE
)


def redact(text: str) -> str:
    """Remove credentials and other request parameters from a message."""
    return _SECRET_PARAMS.sub(r"\1***", text)


def _request_error(endpoint: str, err: Exception) -> TrustApiError:
    return TrustApiError(f"{endpoint}: {type(err).__name__}: {redact(str(err))}")


def _as_int(value: Any) -> int:
    """Status values from the cloud are integers; tolerate odd encodings."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _is_hex(value: Any, lengths: tuple[int, ...]) -> bool:
    return isinstance(value, str) and len(value) in lengths and re.fullmatch(r"[0-9a-fA-F]+", value) is not None


# --------------------------------------------------------------------------
# Crypto and framing (pure functions, unit tested)
# --------------------------------------------------------------------------


def _cipher(aes_key_hex: str, iv: bytes) -> Cipher:
    return Cipher(algorithms.AES(bytes.fromhex(aes_key_hex)), modes.CBC(iv))


def encrypt(plaintext: str, aes_key_hex: str) -> bytes:
    """AES-CBC with a zero IV and PKCS#7 padding; returns IV + ciphertext."""
    iv = bytes(16)
    padder = padding.PKCS7(128).padder()
    data = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    enc = _cipher(aes_key_hex, iv).encryptor()
    return iv + enc.update(data) + enc.finalize()


def decrypt(b64: str, aes_key_hex: str) -> str:
    """Inverse of the cloud's encryption: base64(IV + ciphertext)."""
    raw = base64.b64decode(b64)
    dec = _cipher(aes_key_hex, raw[:16]).decryptor()
    data = dec.update(raw[16:]) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(data) + unpadder.finalize()).decode("utf-8")


def command_payload(kind: str, entity_id: int, function: int, value: int) -> dict:
    """JSON body of a single action, as the app serialises it."""
    if kind not in ENTITY_KINDS:
        raise ValueError(f"Unknown entity kind {kind!r}")
    body: dict[str, Any] = {"id": entity_id, "function": function, "value": value}
    if kind == "group":
        body["update_group_members"] = True
    return {kind: body}


def build_frame(
    mac_hex: str,
    entity_id: int,
    encrypted: bytes,
    msg_type: int = MSG_CONTROL_ENTITY,
    versions: bytes | None = None,
) -> bytes:
    """43-byte header followed by the encrypted payload.

    versions: the hub's data versions (header bytes 13-28), only needed for
    settings messages; the hub returns them in every reply.
    """
    header = bytearray(43)
    header[0] = 1  # frame
    header[2] = msg_type
    mac = bytes.fromhex(mac_hex.replace(":", "").replace("-", ""))[:6]
    header[3 : 3 + len(mac)] = mac
    header[9:13] = FRAME_MAGIC.to_bytes(4, "little")
    if versions is not None and len(versions) == VERSIONS_LEN:
        header[13 : 13 + VERSIONS_LEN] = versions
    header[29:33] = int(entity_id).to_bytes(4, "little")
    header[41:43] = len(encrypted).to_bytes(2, "little")
    return bytes(header) + encrypted


def ack_frame(received: bytes) -> bytes:
    """Acknowledgement of a message from the hub, as the app builds it: next
    frame number, the hub's MAC, a random magic number, no data."""
    header = bytearray(43)
    header[0] = (received[0] + 1) % 255
    header[2] = MSG_ACKNOWLEDGE
    header[3:9] = received[3:9]
    header[9:13] = random.getrandbits(32).to_bytes(4, "little")
    return bytes(header)


def build_command(
    mac_hex: str, aes_key_hex: str, kind: str, entity_id: int, function: int, value: int
) -> bytes:
    payload = json.dumps(command_payload(kind, entity_id, function, value))
    return build_frame(mac_hex, entity_id, encrypt(payload, aes_key_hex))


def build_settings_message(
    mac_hex: str, aes_key_hex: str, msg_type: int, data: dict, versions: bytes | None = None
) -> bytes:
    """GET_USER_SETTINGS / UPDATE_USER_SETTINGS frame (no entity)."""
    payload = json.dumps(data, separators=(",", ":"))
    return build_frame(mac_hex, 0, encrypt(payload, aes_key_hex), msg_type, versions)


def parse_reply(raw: bytes, aes_key_hex: str) -> tuple[int, bytes, str | None, int | None]:
    """(message type, data versions, decrypted data or None, NAK error code)."""
    if len(raw) < 43:
        raise ValueError("short reply")
    msg_type = raw[2]
    versions = bytes(raw[13 : 13 + VERSIONS_LEN])
    length = int.from_bytes(raw[41:43], "little")
    data = raw[43 : 43 + length]
    if msg_type == MSG_NOT_ACKNOWLEDGE:
        return msg_type, versions, None, data[0] if data else None
    text = None
    if len(data) > 16:
        dec = _cipher(aes_key_hex, bytes(data[:16])).decryptor()
        plain = dec.update(bytes(data[16:])) + dec.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        try:
            text = (unpadder.update(plain) + unpadder.finalize()).decode("utf-8", "replace")
        except ValueError:
            text = plain.decode("utf-8", "replace")
    return msg_type, versions, text, None


def _loads(text: str | None) -> Any:
    if not text:
        return None
    try:
        return json.loads(text.strip("\x00 \r\n"))
    except ValueError:
        return None


def _find_key(data: Any, key: str, depth: int = 0) -> Any:
    """First value of `key` in nested JSON (the reply layout is not documented)."""
    if depth > 5:
        return None
    if isinstance(data, dict):
        if key in data:
            return data[key]
        values = data.values()
    elif isinstance(data, list):
        values = data
    else:
        return None
    for value in values:
        found = _find_key(value, key, depth + 1)
        if found is not None:
            return found
    return None



# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


class TrustClient:
    """Stateless HTTP client; credentials are sent with every request."""

    def __init__(self, email: str, password: str, timeout: float = 15) -> None:
        self.email = email
        self.password = password
        self.timeout = timeout
        self.session = requests.Session()
        self.homes: list[dict[str, Any]] = []
        self.aes_key: str | None = None
        self.mac: str | None = None
        self.home_id: str | None = None
        self.home_name: str | None = None
        self._versions: bytes | None = None  # hub data versions from the last reply
        # One message at a time on the LAN, like the app's communication lock:
        # a command waits for a status request in progress (about 0.1 s)
        # instead of running into "busy".
        self._lan_lock = threading.Lock()

    def close(self) -> None:
        """Release the HTTP connection pool."""
        self.session.close()

    # ---- helpers ---------------------------------------------------------

    def _post(self, endpoint: str, data: dict[str, Any]) -> Any:
        try:
            resp = self.session.post(
                f"{API_URL}/{endpoint}", data=data, timeout=self.timeout
            )
        except requests.RequestException as err:
            raise _request_error(endpoint, err) from err
        if resp.status_code == 401:
            raise TrustAuthError("Incorrect e-mail or password")
        if resp.status_code != 200:
            raise TrustApiError(f"{endpoint}: HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as err:
            raise TrustApiError(f"{endpoint}: invalid JSON") from err

    def _auth(self) -> dict[str, str]:
        if self.aes_key is None or self.mac is None:
            raise TrustApiError("No home selected")
        return {
            "email": self.email,
            "mac": self.mac,
            "password_hash": self.password,
            "home_id": "",
        }

    # ---- account ---------------------------------------------------------

    def login(self) -> dict[str, str]:
        """Authenticate; returns {home_id: home_name}."""
        data = self._post(
            "account.php",
            {
                "action": "login",
                "email": self.email,
                "password_hash": self.password,
                "device_unique_id": "android",
                "platform": "",
                "mac": "",
            },
        )
        if not isinstance(data, dict):
            raise TrustAuthError("Unexpected login response")
        self.homes = list(data.get("homes") or [])
        return {str(h.get("home_id")): str(h.get("home_name")) for h in self.homes}

    def select_home(self, home_id: str) -> None:
        for home in self.homes:
            if str(home.get("home_id")) == str(home_id):
                aes_key = str(home.get("aes_key") or "")
                mac = str(home.get("mac") or "").replace(":", "").replace("-", "")
                if not _is_hex(aes_key, (32, 48, 64)) or not _is_hex(mac, (12,)):
                    raise TrustApiError("The cloud returned invalid hub data for this home")
                self.aes_key = aes_key
                self.mac = mac
                self.home_id = str(home.get("home_id"))
                self.home_name = home.get("home_name")
                return
        raise TrustApiError(f"Home {home_id} not found on this account")

    # ---- data ------------------------------------------------------------

    def sync(self) -> list[dict[str, Any]]:
        """All entities of the home with their decrypted 'data' object."""
        # The cloud needs the selected home here: with an empty home_id it now
        # answers with an empty device list for some accounts (issue #1).
        raw = self._post(
            "gateway.php",
            {"action": "sync", **self._auth(), "home_id": self.home_id or ""},
        )
        if not isinstance(raw, list):
            raise TrustApiError("Unexpected sync response")
        if not raw:
            _LOGGER.warning("The Trust cloud returned no devices for this home")
        out: list[dict[str, Any]] = []
        for item in raw:
            try:
                data = json.loads(decrypt(item.get("data", ""), self.aes_key or ""))
            except Exception as err:  # noqa: BLE001 - skip undecodable rows
                _LOGGER.debug("Skipping entity %s: %s", item.get("id"), err)
                continue
            try:
                entity_id = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict) or not 0 <= entity_id < 2**32:
                continue
            out.append({"id": entity_id, "data": data})
        return out

    def get_statuses(self, entity_ids: list[int]) -> dict[int, list[int]]:
        """Current function values per entity id."""
        if not entity_ids:
            return {}
        raw = self._post(
            "entity.php",
            {
                "action": "get-multiple",
                **self._auth(),
                "entity_id": json.dumps([int(i) for i in entity_ids]),
            },
        )
        if not isinstance(raw, list):
            raise TrustApiError("Unexpected status response")
        out: dict[int, list[int]] = {}
        for item in raw:
            status = item.get("status")
            if not status:
                continue
            try:
                decoded = json.loads(decrypt(status, self.aes_key or ""))
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Undecodable status for %s: %s", item.get("id"), err)
                continue
            if not isinstance(decoded, dict):
                continue
            try:
                entity_id = int(item["id"])
            except (KeyError, TypeError, ValueError):
                continue
            for kind in ENTITY_KINDS:
                if isinstance(decoded.get(kind), dict):
                    functions = decoded[kind].get("functions") or []
                    if isinstance(functions, list):
                        out[entity_id] = [_as_int(v) for v in functions[:256]]
                    break
        return out

    def check_status(self, entity_id: int) -> tuple[list[int], int] | None:
        """One entity's status through entity.php?action=check, as the app's
        energy screen asks for the P1 module every 10 s while it is open.

        Observed (issue #3): the hub uploads fresh P1 values only for a few
        minutes after the app asked this way; get-multiple alone returns the
        last uploaded values, which can be hours old. The answer is a JSON
        array [data_version, data, status_version, status], status being
        base64(IV + AES). Returns (functions, status_version), or None."""
        raw = self._post(
            "entity.php",
            {
                "action": "check",
                "email": self.email,
                "mac": self.mac or "",
                "password_hash": self.password,
                "entity_id": str(int(entity_id)),
            },
        )
        if not isinstance(raw, list) or len(raw) < 4 or not raw[3]:
            return None
        try:
            version = int(raw[2])
            decoded = json.loads(decrypt(raw[3], self.aes_key or ""))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Undecodable check answer for %s: %s", entity_id, err)
            return None
        if not isinstance(decoded, dict):
            return None
        for kind in ENTITY_KINDS:
            if isinstance(decoded.get(kind), dict):
                functions = decoded[kind].get("functions") or []
                if isinstance(functions, list):
                    return [_as_int(v) for v in functions[:256]], version
        return None

    # ---- commands --------------------------------------------------------

    def send(
        self,
        kind: str,
        entity_id: int,
        function: int,
        value: int,
        local_address: str | None = None,
    ) -> None:
        """Send one action; tries the hub on the LAN first when configured."""
        _LOGGER.debug("Command: %s %s function %s = %s", kind, entity_id, function, value)
        frame = build_command(
            self.mac or "", self.aes_key or "", kind, entity_id, function, int(value)
        )
        self._deliver(frame, local_address)

    def _deliver(self, frame: bytes, local_address: str | None) -> None:
        if local_address:
            try:
                # Like the app: when the hub answers "busy" (e.g. it is still
                # handling the previous command), wait a moment and send again.
                reply = self._exchange(
                    frame, local_address, busy_retries=COMMAND_BUSY_RETRIES
                )
            except OSError as err:
                _LOGGER.debug("Local send to %s failed (%s), using cloud", local_address, err)
            else:
                if len(reply) > 43 and reply[2] == MSG_NOT_ACKNOWLEDGE:
                    if reply[43] in BUSY_ERRORS:
                        _LOGGER.debug("Hub stayed busy, sending through the cloud")
                        self._send_cloud(frame)
                        return
                    _LOGGER.debug("Hub refused the command (error %s)", reply[43])
                else:
                    _LOGGER.debug("Sent on the LAN, reply type %s", reply[2] if len(reply) > 2 else None)
                return
        self._send_cloud(frame)

    def _exchange(
        self,
        frame: bytes,
        host: str,
        expect_data: bool = False,
        timeout: float = 2.0,
        busy_retries: int = BUSY_RETRIES,
    ) -> bytes:
        """Send a message on the LAN the way the app does and return the reply.

        - "busy" (NAK 17-20): wait 40-60 ms and send again, up to 20 times;
        - a request is first acknowledged, then answered in a second packet;
        - every answer is acknowledged, as the app does: without that the hub
          waits about a second for the acknowledgement before it handles the
          next message (measured on a real hub, issue #2).
        """
        with self._lan_lock:
            return self._exchange_locked(frame, host, expect_data, timeout, busy_retries)

    def _exchange_locked(
        self,
        frame: bytes,
        host: str,
        expect_data: bool,
        timeout: float,
        busy_retries: int = BUSY_RETRIES,
    ) -> bytes:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        try:
            reply = b""
            addr: Any = None
            for _attempt in range(busy_retries + 1):
                sock.sendto(frame, (host, LOCAL_PORT))
                reply, addr = sock.recvfrom(8192)
                if len(reply) > 43 and reply[2] == MSG_NOT_ACKNOWLEDGE and reply[43] in BUSY_ERRORS:
                    _LOGGER.debug("Hub busy (error %s), retrying", reply[43])
                    time.sleep(random.uniform(0.04, 0.06))
                    continue
                break
            if expect_data and len(reply) >= 3 and reply[2] == MSG_ACKNOWLEDGE:
                try:
                    reply, addr = sock.recvfrom(8192)  # the actual answer
                except socket.timeout:
                    pass  # only an acknowledgement came
            if len(reply) >= 43 and reply[2] not in (MSG_ACKNOWLEDGE, MSG_NOT_ACKNOWLEDGE):
                try:
                    sock.sendto(ack_frame(reply), addr)
                except OSError as err:
                    _LOGGER.debug("Acknowledging the hub's answer failed: %s", err)
            return reply
        finally:
            sock.close()

    # ---- finding the hub on the LAN ------------------------------------------

    def discover(self, timeout: float = 3.0) -> str | None:
        """The hub's IP address, found like the app does it.

        The app broadcasts an ANNOUNCEMENT (frame 254, {"SID": random}) for its
        hub's MAC to port 2012; the hub answers, and the answer's source is
        its address. The MAC comes from the Trust account, so nothing has to be
        entered. Returns None when no hub answers (e.g. Home Assistant runs in
        a container without host networking).
        """
        if not self.mac or not self.aes_key:
            return None
        mac = bytes.fromhex(self.mac.replace(":", "").replace("-", ""))[:6]
        payload = encrypt(json.dumps({"SID": format(random.getrandbits(31), "x")}), self.aes_key)
        frame = bytearray(build_frame(self.mac, 0, payload, MSG_ANNOUNCEMENT))
        frame[0] = 254  # frame number used by the app for announcements
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.5)
            deadline = time.monotonic() + timeout
            sock.sendto(bytes(frame), ("255.255.255.255", LOCAL_PORT))
            while time.monotonic() < deadline:
                try:
                    reply, addr = sock.recvfrom(8192)
                except socket.timeout:
                    continue
                if len(reply) >= 9 and reply[3:9] == mac and addr[1] == LOCAL_PORT:
                    return str(addr[0])
        except OSError as err:
            _LOGGER.debug("Hub discovery failed: %s", err)
        finally:
            sock.close()
        return None

    # ---- statuses from the hub on the LAN (experimental) -------------------

    def get_status_local(self, entity_id: int, local_address: str) -> list[int] | None:
        """One device's function values asked from the hub (None if not answered).

        The app never does this; the layout was measured on a real hub (#2):
        GET_ENTITY_STATUS with {"id": <id>} is answered with
        {"module": {"id": ..., "functions": [...]}} (type 128). The answer is
        acknowledged by _exchange, so the next request is answered at once.
        """
        return self.read_status_local(entity_id, local_address)[0]

    def read_status_local(
        self, entity_id: int, local_address: str, busy_retries: int = BUSY_RETRIES
    ) -> tuple[list[int] | None, bool]:
        """A device's function values from the hub, and whether the hub replied
        at all: (None, True) means it answered, but busy or without a status;
        (None, False) means no reply (unreachable)."""
        frame = build_frame(
            self.mac or "",
            entity_id,
            encrypt(json.dumps({"id": entity_id}), self.aes_key or ""),
            MSG_GET_ENTITY_STATUS,
        )
        try:
            raw = self._exchange(
                frame,
                local_address,
                expect_data=True,
                timeout=STATUS_TIMEOUT,
                busy_retries=busy_retries,
            )
        except OSError:
            return None, False
        try:
            msg_type, _versions, text, _code = parse_reply(raw, self.aes_key or "")
        except ValueError:
            return None, True
        if msg_type in (MSG_NOT_ACKNOWLEDGE, MSG_ACKNOWLEDGE):
            return None, True
        functions = _find_key(_loads(text), "functions")
        if not isinstance(functions, list):
            return None, True
        return [_as_int(v) for v in functions[:256]], True

    def get_statuses_local(
        self, entity_ids: list[int], local_address: str, budget: float = LOCAL_STATUS_BUDGET
    ) -> tuple[dict[int, list[int]], int]:
        """Statuses asked from the hub one by one, within ``budget`` seconds.

        Returns the answers and how many devices were asked, so the caller can
        continue with the rest next time. Stops early when the first three
        requests all go unanswered (the hub is not reachable).
        """
        out: dict[int, list[int]] = {}
        deadline = time.monotonic() + budget
        asked = 0
        for entity_id in entity_ids:
            if asked and time.monotonic() > deadline:
                break
            asked += 1
            status = self.get_status_local(entity_id, local_address)
            if status is not None:
                out[entity_id] = status
            elif asked >= 3 and not out:
                break
        return out, asked

    def probe_local_status(self, kind: str, entity_id: int, local_address: str) -> list[dict]:
        """Raw replies to a few status-request layouts, for the diagnostics file.

        Each request is timed packet by packet, to find out where the time of
        a status request goes. "resend" answers "busy" by sending again, like
        normal commands; "wait" sends once and only listens. Answers are
        acknowledged, as in normal operation.
        """
        variants = [
            ("kind_id", "resend", {kind: {"id": entity_id}}),
            ("id", "resend", {"id": entity_id}),
            ("id", "wait", {"id": entity_id}),
            ("empty", "resend", {}),
        ]
        results: list[dict] = []
        for name, mode, data in variants:
            frame = build_frame(
                self.mac or "", entity_id, encrypt(json.dumps(data), self.aes_key or ""),
                MSG_GET_ENTITY_STATUS,
            )
            try:
                raw, timing = self._exchange_traced(
                    frame, local_address, mode == "resend", ack_answer=True
                )
            except OSError as err:
                results.append({"request": name, "mode": mode, "failed": f"{type(err).__name__}: {err}"})
                continue
            result: dict[str, Any] = {"request": name, "mode": mode, "timing": timing}
            if raw is None:
                result["reply_type"] = None  # no answer within PROBE_WAIT
            else:
                try:
                    msg_type, _v, text, code = parse_reply(raw, self.aes_key or "")
                except ValueError as err:
                    result["failed"] = f"ValueError: {err}"
                else:
                    result.update(
                        {
                            "reply_type": msg_type,
                            "error": code,
                            "segment": raw[1] if len(raw) > 1 else None,
                            "data": (text or "")[:1500],
                        }
                    )
            results.append(result)
        return results

    def probe_acknowledgement(self, entity_id: int, local_address: str) -> list[dict]:
        """Does acknowledging an answer let the hub answer the next request at once?

        After answering a status request the hub stays silent for about a
        second (issue #2). The app acknowledges every message it receives from
        the hub; this integration does not. Each run sends the same status
        request twice in a row and times the second one: without and with an
        acknowledgement of the answers, and with the integration's fixed frame
        header or a fresh random magic number per request (as the app does),
        in case the hub takes an identical second request for a duplicate.
        """
        runs: list[dict] = []
        payload = encrypt(json.dumps({"id": entity_id}), self.aes_key or "")
        for ack, new_magic in [(False, False), (True, False), (False, True), (True, True)]:
            # let the hub finish what came before (also before the first run:
            # right after a refused request it answers "busy" for a moment)
            time.sleep(PROBE_SETTLE)
            run: dict[str, Any] = {"ack": ack, "new_magic": new_magic, "requests": []}
            for _ in range(2):
                frame = bytearray(
                    build_frame(self.mac or "", entity_id, payload, MSG_GET_ENTITY_STATUS)
                )
                if new_magic:
                    frame[9:13] = random.getrandbits(32).to_bytes(4, "little")
                try:
                    raw, timing = self._exchange_traced(
                        bytes(frame), local_address, True, ack_answer=ack
                    )
                except OSError as err:
                    run["requests"].append({"failed": f"{type(err).__name__}: {err}"})
                    break
                msg_type = raw[2] if raw is not None and len(raw) > 2 else None
                error = raw[43] if msg_type == MSG_NOT_ACKNOWLEDGE and len(raw) > 43 else None
                run["requests"].append({"reply_type": msg_type, "error": error, **timing})
                if raw is None:
                    break  # no answer: do not wait for a second one
            requests = run["requests"]
            run["second_request_ms"] = (
                requests[1].get("total_ms") if len(requests) > 1 else None
            )
            runs.append(run)
            if not requests or requests[0].get("reply_type") is None:
                break  # the hub does not answer at all; stop here
        return runs

    def _exchange_traced(
        self, frame: bytes, host: str, resend_on_busy: bool, ack_answer: bool = False
    ) -> tuple[bytes | None, dict[str, Any]]:
        """Like _exchange, but records when each packet was sent and received.

        Returns the answer (None if none came within PROBE_WAIT) and the
        timing: total time, number of sends, number of "busy" replies, and the
        packets in order (milliseconds from the first send). With
        ``ack_answer`` the answer is acknowledged the way the app acknowledges
        every message it receives from the hub.
        """
        with self._lan_lock:
            return self._exchange_traced_locked(frame, host, resend_on_busy, ack_answer)

    def _exchange_traced_locked(
        self, frame: bytes, host: str, resend_on_busy: bool, ack_answer: bool
    ) -> tuple[bytes | None, dict[str, Any]]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.25)
        start = time.monotonic()
        events: list[dict[str, Any]] = []
        answer: bytes | None = None
        sends = busy = 0

        def now_ms() -> int:
            return round((time.monotonic() - start) * 1000)

        try:
            sock.sendto(frame, (host, LOCAL_PORT))
            sends = 1
            events.append({"t_ms": 0, "event": "send"})
            while time.monotonic() - start < PROBE_WAIT:
                try:
                    reply, _addr = sock.recvfrom(8192)
                except socket.timeout:
                    continue
                msg_type = reply[2] if len(reply) > 2 else None
                event: dict[str, Any] = {"t_ms": now_ms(), "event": "reply", "type": msg_type}
                is_nak = msg_type == MSG_NOT_ACKNOWLEDGE and len(reply) > 43
                if is_nak:
                    event["error"] = reply[43]
                events.append(event)
                if msg_type == MSG_ACKNOWLEDGE:
                    continue  # the answer follows in another packet
                if is_nak and reply[43] in BUSY_ERRORS:
                    busy += 1
                    if resend_on_busy and sends <= BUSY_RETRIES:
                        time.sleep(random.uniform(0.04, 0.06))
                        sock.sendto(frame, (host, LOCAL_PORT))
                        sends += 1
                        events.append({"t_ms": now_ms(), "event": "send"})
                    continue
                answer = reply
                if ack_answer and msg_type != MSG_NOT_ACKNOWLEDGE and len(reply) >= 43:
                    sock.sendto(ack_frame(reply), _addr)
                    events.append({"t_ms": now_ms(), "event": "ack"})
                break
        finally:
            sock.close()
        return answer, {
            "total_ms": now_ms(),
            "sends": sends,
            "busy_replies": busy,
            "events": events[:80],
        }

    # ---- hub settings, information and restart --------------------------------

    def get_setting(self, key: str, local_address: str | None) -> Any:
        """One hub setting, asked on the LAN like the app (None if unknown).

        The reply also carries the hub's data versions, which a settings
        update must repeat.
        """
        if not local_address:
            return None
        frame = build_settings_message(
            self.mac or "", self.aes_key or "", MSG_GET_USER_SETTINGS, {"user_setting": key}
        )
        try:
            raw = self._exchange(frame, local_address, expect_data=True)
            msg_type, versions, text, code = parse_reply(raw, self.aes_key or "")
        except (OSError, ValueError) as err:
            _LOGGER.debug("Reading the hub setting %s failed: %s", key, err)
            return None
        _LOGGER.debug("Hub setting %s: reply type %s, error %s", key, msg_type, code)
        if msg_type == MSG_NOT_ACKNOWLEDGE:
            return None
        self._versions = versions
        return _find_key(_loads(text), key)

    def set_setting(self, data: dict[str, Any], local_address: str | None) -> None:
        """Change hub settings (UPDATE_USER_SETTINGS with only these keys, like the app)."""
        if local_address:
            self.get_setting(next(iter(data)), local_address)  # refreshes the data versions
            frame = build_settings_message(
                self.mac or "", self.aes_key or "", MSG_UPDATE_USER_SETTINGS, data, self._versions
            )
            try:
                raw = self._exchange(frame, local_address)
            except OSError as err:
                _LOGGER.debug("Local settings update failed (%s), using cloud", err)
            else:
                try:
                    msg_type, versions, _text, code = parse_reply(raw, self.aes_key or "")
                except ValueError:
                    return
                _LOGGER.debug("Settings update reply: type %s, error %s", msg_type, code)
                if msg_type == MSG_NOT_ACKNOWLEDGE:
                    if code in BUSY_ERRORS:
                        raise TrustApiError(f"The hub stayed busy, try again later (error {code})")
                    raise TrustApiError(f"The hub refused the setting (error {code})")
                self._versions = versions
                return
        frame = build_settings_message(
            self.mac or "", self.aes_key or "", MSG_UPDATE_USER_SETTINGS, data, self._versions
        )
        self._send_cloud(frame)

    def get_led(self, local_address: str | None) -> str | None:
        value = self.get_setting("led", local_address)
        return value if value in LED_STATES else None

    def set_led(self, state: str, local_address: str | None) -> None:
        if state not in LED_STATES:
            raise ValueError(f"Unknown LED state {state!r}")
        self.set_setting({"led": state}, local_address)

    def get_device_info(self, local_address: str | None) -> dict[str, Any] | None:
        """GET_DEVICE_INFO: firmware/hardware/Zigbee versions (LAN only)."""
        if not local_address:
            return None
        frame = build_frame(self.mac or "", 0, b"", MSG_GET_DEVICE_INFO)
        try:
            raw = self._exchange(frame, local_address, expect_data=True)
            msg_type, _versions, text, code = parse_reply(raw, self.aes_key or "")
        except (OSError, ValueError) as err:
            _LOGGER.debug("Reading the hub information failed: %s", err)
            return None
        _LOGGER.debug("Hub information: reply type %s, error %s", msg_type, code)
        data = _loads(text)
        return data if isinstance(data, dict) else None

    def reboot(self, local_address: str | None) -> None:
        """Restart the hub (REMOTE_REBOOT, as in the app's settings)."""
        data = {"reboot": "requested", "magic": random.randint(0, 2**31 - 1)}
        frame = build_settings_message(self.mac or "", self.aes_key or "", MSG_REMOTE_REBOOT, data)
        if local_address:
            try:
                raw = self._exchange(frame, local_address)
            except OSError as err:
                _LOGGER.debug("Local restart request failed (%s), using cloud", err)
            else:
                if len(raw) > 43 and raw[2] == MSG_NOT_ACKNOWLEDGE:
                    raise TrustApiError(f"The hub refused the restart (error {raw[43]})")
                return
        self._send_cloud(frame)

    def _send_cloud(self, frame: bytes) -> None:
        if self.mac is None:
            raise TrustApiError("No home selected")
        try:
            resp = self.session.get(
                f"{API_URL}/command.php",
                params={
                    "action": "add",
                    "email": self.email,
                    "mac": self.mac,
                    "password_hash": self.password,
                    "device_unique_id": "",
                    "command": frame.hex(),
                },
                timeout=self.timeout,
            )
        except requests.RequestException as err:
            raise _request_error("command.php", err) from err
        if resp.status_code == 401:
            raise TrustAuthError("Incorrect e-mail or password")
        if resp.status_code != 200:
            raise TrustApiError(f"command.php: HTTP {resp.status_code}")
