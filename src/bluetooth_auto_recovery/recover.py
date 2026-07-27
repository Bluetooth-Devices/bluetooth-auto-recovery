"""Automatic recovery for bluetooth adapters."""

from __future__ import annotations

import array
import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from enum import Enum, auto
import errno
from functools import cached_property
import logging
from pathlib import Path
import socket
import struct

try:
    from fcntl import ioctl
except ImportError:  # pragma: no cover - platform without fcntl
    ioctl = None  # type: ignore[assignment]

try:
    # pyric.utils sets __name__ = "utils", so "from pyric.utils import rfkill"
    # raises ModuleNotFoundError; import the submodule by its full path and keep
    # ruff's PLR0402 autofix from rewriting it back.
    import pyric.utils.rfkill as rfkill  # noqa: PLR0402
except ImportError:  # pragma: no cover - platform without pyric
    rfkill = None

from typing import TYPE_CHECKING, Any

from bluetooth_adapters import get_adapters_from_hci
from btsocket import btmgmt_protocol, btmgmt_socket
from btsocket.btmgmt_socket import AF_BLUETOOTH, BTPROTO_HCI
import pyric.net.wireless.rfkill_h as rfkh
from usb_devices import BluetoothDevice, NotAUSBDeviceError

from .models import AdapterRecoveryResult
from .util import asyncio_timeout

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_LOGGER = logging.getLogger(__name__)

POWER_OFF_TIME = 2
POWER_ON_TIME = 3
MAX_RFKILL_TIME = 3
DBUS_REGISTER_TIME = 3.5
# After an rfkill unblock the kernel clears the soft block asynchronously.
# Poll for it instead of a single fixed wait, bounded by RFKILL_UNBLOCK_GRACE_TIME
# of wall-clock time (>= the old DBUS_REGISTER_TIME grace) and re-checking every
# RFKILL_UNBLOCK_POLL_INTERVAL seconds.
RFKILL_UNBLOCK_GRACE_TIME = 4.5
RFKILL_UNBLOCK_POLL_INTERVAL = 1.5

# A USB reset disconnects the adapter and forces a re-enumeration, after which
# it must also re-register with BlueZ. On slower systems (e.g. Raspberry Pi /
# Home Assistant) this can take longer than a single DBUS_REGISTER_TIME wait,
# so we poll for the adapter to reappear instead of giving up after one lookup.
POST_RESET_LOOKUP_ATTEMPTS = 3
POST_RESET_LOOKUP_RETRY_TIME = 2

MGMT_PROTOCOL_TIMEOUT = 5

# Every mgmt event, including DEVICE_FOUND for all adapters, is broadcast to
# every control socket, and each recv returns exactly one message: a 6 byte
# header plus up to 65535 bytes of parameters.
_HEADER_SIZE = 6
_RECV_SIZE = _HEADER_SIZE + 0xFFFF
# Low bytes of the Command Complete (0x0001) and Command Status (0x0002) event
# codes, the only events that carry a command reply.
_REPLY_EVENT_CODES = (0x01, 0x02)
_CONNECTION_CLOSED = "Connection was closed"
# Messages read per wake-up. Reading the queue down in one callback keeps it
# from filling during scan bursts (a full queue makes the kernel drop command
# replies with ENOMEM), while the bound stops a flood from starving the loop.
_MAX_READS_PER_WAKEUP = 64

# https://git.kernel.org/pub/scm/bluetooth/bluez.git/tree/lib/hci.h
HCIDEVUP = 0x400448C9  # 201
HCIDEVDOWN = 0x400448CA  # 202


class USBResetOutcome(Enum):
    """Outcome of a USB reset attempt."""

    SUCCEEDED = auto()  # reset attempted and succeeded
    FAILED = auto()  # reset attempted but failed
    NOT_APPLICABLE = auto()  # adapter is not a USB device


@dataclass
class RFKillInfo:
    """RFKill info."""

    soft_block: bool | None
    hard_block: bool | None
    idx: int | None


def rfkill_unblock(adapter: MGMTBluetoothCtl, rfkill_idx: int) -> bool:
    """Try to remove an rfkill soft block."""
    try:
        with Path(rfkill.dpath).open("wb") as fout:
            fout.write(
                rfkh.rfkill_event(
                    rfkill_idx, rfkh.RFKILL_TYPE_ALL, rfkh.RFKILL_OP_CHANGE, 0, 0
                )
            )
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception(
            "RF kill switch unblock of %s (rfkill_idx:%s) failed",
            adapter.name,
            rfkill_idx,
        )
        return False

    return True


def rfkill_list_bluetooth(adapter: MGMTBluetoothCtl) -> RFKillInfo:
    """Execute the rfkill list bluetooth command."""
    undetermined = RFKillInfo(None, None, None)
    try:
        rfkill_dict = rfkill.rfkill_list()
    except (FileNotFoundError, IndexError, PermissionError, UnicodeDecodeError) as ex:
        _LOGGER.debug(
            "RF kill switch check skipped for %s (%s): %s",
            adapter.name,
            type(ex).__name__,
            ex,
        )
        return undetermined
    except Exception:  # pylint: disable=broad-except
        _LOGGER.exception("RF kill switch check failed for %s", adapter.name)
        return undetermined

    rfkill_hci_state = rfkill_dict.get(adapter.hci_name)
    if rfkill_hci_state is None:
        _LOGGER.debug(
            "RF kill switch check failed - no data for %s. Available data: %s",
            adapter.name,
            rfkill_dict,
        )
        return undetermined

    return RFKillInfo(
        rfkill_hci_state["soft"], rfkill_hci_state["hard"], rfkill_hci_state["idx"]
    )


def _succeeded(response: btmgmt_protocol.Response) -> bool:
    """Return True if a mgmt command reply has status 0x00 (Success)."""
    return response.event_frame.status.value == 0x00


class BluetoothMGMTProtocol:
    """Bluetooth MGMT protocol."""

    def __init__(self, timeout: float, sock: socket.socket) -> None:
        """Initialize the protocol."""
        self.future: asyncio.Future[btmgmt_protocol.Response] | None = None
        # True from start_reading() until the socket is closed. The reader
        # registered in start_reading() is the only code that reads the socket.
        self.connected = False
        self.timeout = timeout
        self.loop = asyncio.get_running_loop()
        self.sock = sock
        # Cached in start_reading(): fileno() is -1 once the socket is closed.
        self._fd = -1
        # The command whose reply the pending future is waiting for.
        self._opcode: btmgmt_protocol.Commands | None = None
        # Reused for every read so a recv does not allocate a 64 KiB object.
        self._recv_view = memoryview(bytearray(_RECV_SIZE))

    def start_reading(self) -> None:
        """Register the socket's reader with the event loop."""
        self.sock.setblocking(False)
        self._fd = self.sock.fileno()
        self.loop.add_reader(self._fd, self._read_ready)
        self.connected = True

    def _read_ready(self) -> None:
        """Read the queued mgmt messages, up to a bound per wake-up."""
        sock = self.sock
        view = self._recv_view
        for _ in range(_MAX_READS_PER_WAKEUP):
            try:
                size = sock.recv_into(view)
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                self._fail(exc)
                return
            if not size:
                self._fail(None)
                return
            # Only a command reply can resolve the pending future, so skip the
            # copy and parse for everything else (mostly DEVICE_FOUND events).
            # Each recv is one whole message, so its size must match the
            # header's parameter length.
            future = self.future
            if (
                future is None
                or future.done()
                or size < _HEADER_SIZE
                or view[0] not in _REPLY_EVENT_CODES
                or view[1]
            ):
                continue
            if size != _HEADER_SIZE + (view[4] | view[5] << 8):
                # Almost certainly the reply the waiting command needs.
                _LOGGER.warning(
                    "Ignoring malformed Bluetooth management reply of %s bytes",
                    size,
                )
                continue
            try:
                self.data_received(bytes(view[:size]))
            except Exception as exc:
                _LOGGER.exception("Failed to process Bluetooth management reply")
                self._fail(exc)
                return

    def _fail(self, exc: Exception | None) -> None:
        """Report the lost socket, then close it."""
        if not self.connected:
            return
        if exc:
            _LOGGER.warning("Bluetooth management socket connection lost: %s", exc)
        else:
            _LOGGER.warning("Bluetooth management socket closed by the kernel")
        self.close()

    def close(self) -> bool:
        """Stop reading and close the socket; return False if already closed."""
        if not self.connected:
            return False
        self.connected = False
        try:
            self.loop.remove_reader(self._fd)
        finally:
            btmgmt_socket.close(self.sock)
            # A command waiting for its reply fails now instead of timing out.
            if self.future and not self.future.done():
                self.future.set_exception(
                    btmgmt_socket.BluetoothSocketError(_CONNECTION_CLOSED)
                )
        return True

    def data_received(self, data: bytes) -> None:
        """Handle one mgmt message."""
        try:
            if (
                self.future
                and not self.future.done()
                and (response := btmgmt_protocol.reader(data))
                # A late reply to an earlier command must not resolve this one.
                # Error replies (Command Status, or Command Complete with no
                # parameters) resolve it too, so callers check the status and
                # get it at once instead of waiting out the timeout.
                and response.event_frame.command_opcode == self._opcode
            ):
                self.future.set_result(response)
        except ValueError as ex:
            # ValueError: 47 is not a valid Events may happen on newer kernels
            # and we need to ignore these events
            _LOGGER.debug("Error parsing response: %s", ex)

    async def send(self, *args: Any) -> btmgmt_protocol.Response:
        """Send command."""
        if not self.connected:
            raise btmgmt_socket.BluetoothSocketError(_CONNECTION_CLOSED)
        pkt_objs = btmgmt_protocol.command(*args)
        self._opcode = btmgmt_protocol.Commands[args[0]]
        self.future = self.loop.create_future()
        # Use sock.send and ignore its return value: on some kernels (e.g. Odroid
        # M1 with 6.12.43-haos) sendto() returns 0 even though the data was sent.
        # See: https://github.com/Bluetooth-Devices/habluetooth/pull/303
        # See: https://github.com/home-assistant/core/issues/152204
        data = b"".join(frame.octets for frame in pkt_objs if frame)
        self.sock.send(data)
        cancel_timeout = self.loop.call_later(
            self.timeout, self._timeout_future, self.future
        )
        try:
            return await self.future
        finally:
            cancel_timeout.cancel()
            self.future = None

    def _timeout_future(self, future: asyncio.Future[btmgmt_protocol.Response]) -> None:
        if future and not future.done():
            future.set_exception(asyncio.TimeoutError("Timeout waiting for response"))


class MGMTBluetoothCtl:
    """Class to control interfaces using the BlueZ management API."""

    def __init__(self, hci_name: str, mac: str, timeout: float) -> None:
        """Initialize the control class."""
        # These get set when we enumerate the controllers
        self.idx: int | None = None
        self.hci_name: str | None = None
        self.mac: str | None = None

        # This is what we expect to find
        self._expected_bdaddr = mac.upper()
        self._expected_hci_name = hci_name

        # Internal state
        self.timeout = timeout
        self.protocol: BluetoothMGMTProtocol | None = None
        self.presented_list: dict[int, str] = {}
        self.sock: socket.socket | None = None

    @cached_property
    def name(self) -> str:
        """Return the name of the adapter."""
        return f"{self.hci_name} [{self.mac}] ({self.idx})"

    @property
    def _require_protocol(self) -> BluetoothMGMTProtocol:
        """Return the protocol, raising if the adapter has not been set up.

        Methods that talk to the kernel via MGMT can only run after ``setup()``
        has populated ``self.protocol``. Returning the narrowed type from a
        single accessor avoids the ``assert self.protocol is not None`` pattern
        at every call site — asserts are stripped under ``python -O`` and a
        ``NoneType has no attribute 'send'`` is a worse error than a typed one.
        """
        if self.protocol is None:
            msg = f"{type(self).__name__}.setup() has not been called"
            raise RuntimeError(msg)
        return self.protocol

    @property
    def require_idx(self) -> int:
        """Return the controller index, raising if not yet discovered.

        ``self.idx`` is populated by ``_find_controller``. Helpers that need
        the index after setup use this accessor to avoid the strip-``-O``-
        unsafe ``assert adapter.idx is not None`` pattern.
        """
        if self.idx is None:
            msg = f"{type(self).__name__} controller index not discovered"
            raise RuntimeError(msg)
        return self.idx

    @property
    def require_hci_name(self) -> str:
        """Return the hci device name, raising if not yet discovered.

        Mirror of :pyattr:`require_idx` for ``self.hci_name``.
        """
        if self.hci_name is None:
            msg = f"{type(self).__name__} hci_name not discovered"
            raise RuntimeError(msg)
        return self.hci_name

    async def close(self) -> None:
        """Close the management interface."""
        if self.protocol:
            self.protocol.close()
            self.protocol = None
        self.sock = None

    async def setup(self) -> None:
        """Set up management interface."""
        sock = btmgmt_socket.open()
        try:
            protocol = BluetoothMGMTProtocol(self.timeout, sock)
            protocol.start_reading()
        except BaseException:
            btmgmt_socket.close(sock)
            raise
        self.sock = sock
        self.protocol = protocol
        await self._find_controller()

    async def _find_controller(self) -> None:
        """Find the controller."""
        if await self._match_from_hci_adapters():
            return
        if not await self._match_from_controller_index_list():
            return
        self._fallback_by_expected_hci_name()

    async def _match_from_hci_adapters(self) -> bool:
        """Try to identify the controller via the hci device list.

        Returns True when a match has been recorded on ``self``.
        """
        loop = asyncio.get_running_loop()
        adapters_from_hci = await loop.run_in_executor(None, get_adapters_from_hci)
        if not adapters_from_hci:
            return False
        _LOGGER.debug("Found adapters from hci: %s", adapters_from_hci)
        for adapter in adapters_from_hci.values():
            if adapter["bdaddr"] == self._expected_bdaddr:
                self.idx = adapter["dev_id"]
                self.hci_name = adapter["name"]
                self.mac = adapter["bdaddr"]
                _LOGGER.debug(
                    "Found adapter %s by mac in hci device as %s",
                    self.mac,
                    self.idx,
                )
                return True

        for adapter in adapters_from_hci.values():
            if adapter["name"] == self._expected_hci_name:
                self.idx = adapter["dev_id"]
                self.hci_name = adapter["name"]
                self.mac = adapter["bdaddr"]
                _LOGGER.debug(
                    "Found adapter %s by name as hci device %s as %s",
                    self.mac,
                    self._expected_hci_name,
                    self.idx,
                )
                return True
        return False

    async def _match_from_controller_index_list(self) -> bool:
        """Populate ``presented_list`` from the MGMT controller index list.

        Returns False when the index list could not be read or is empty
        (caller should stop). Returns True otherwise — a successful match
        is recorded on ``self``; absence of a match leaves the caller free
        to attempt the hci-name fallback.
        """
        protocol = self._require_protocol
        idxdata = await protocol.send("ReadControllerIndexList", None)
        if not _succeeded(idxdata):
            _LOGGER.error(
                "Unable to get hci controllers index list! Event frame status: %s",
                idxdata.event_frame.status,
            )
            return False
        if idxdata.cmd_response_frame.num_controllers == 0:
            _LOGGER.warning("There are no BT controllers present in the system!")
            return False
        hci_idx_list = getattr(idxdata.cmd_response_frame, "controller_index[i]")
        _LOGGER.debug("hci_idx_list: %s", hci_idx_list)
        for idx in hci_idx_list:
            hci_info = await protocol.send("ReadControllerInformation", idx)
            _LOGGER.debug("controller idx %s: %s", idx, hci_info)
            if not _succeeded(hci_info):
                # The controller may have gone away since the index list.
                _LOGGER.debug(
                    "Skipping controller idx %s: %s", idx, hci_info.event_frame.status
                )
                continue
            response = hci_info.cmd_response_frame
            mac: str = response.address.upper()
            self.presented_list[idx] = mac
            if self._expected_bdaddr == mac:
                _LOGGER.debug(
                    "Found adapter %s by mac by reading controller info %s", mac, idx
                )
                self.idx = idx
                self.hci_name = f"hci{idx}"
                self.mac = mac
                break
        return True

    def _fallback_by_expected_hci_name(self) -> None:
        """Match by expected hci name when no bdaddr match was found."""
        if self.idx is not None:
            return
        expected_hci = hci_name_to_number(self._expected_hci_name)
        if maybe_mac := self.presented_list.get(expected_hci):
            _LOGGER.warning(
                "The mac address %s was not found in the adapter list: %s, "
                "falling back to matching by %s",
                self._expected_bdaddr,
                self.presented_list,
                self._expected_hci_name,
            )
            self.idx = expected_hci
            self.hci_name = self._expected_hci_name
            self.mac = maybe_mac

    async def get_powered(self) -> bool | None:
        """Powered state of the interface."""
        protocol = self._require_protocol
        if self.idx is not None:
            response = await protocol.send("ReadControllerInformation", self.idx)
            if not _succeeded(response):
                _LOGGER.debug(
                    "Reading %s power state failed: %s",
                    self.name,
                    response.event_frame.status,
                )
                return None
            return response.cmd_response_frame.current_settings.get(
                btmgmt_protocol.SupportedSettings.Powered
            )
        return None

    async def set_powered(self, new_state: bool) -> bool:
        """Set the powered state of the interface."""
        response = await self._require_protocol.send(
            "SetPowered", self.idx, int(new_state is True)
        )
        return _succeeded(response)

    async def wait_for_power_state(
        self, new_state: bool, timeout: float
    ) -> bool | None:
        """Wait for the adapter to be powered on or off."""
        _ = self._require_protocol
        current_state: bool | None = not new_state
        try:
            async with asyncio_timeout(timeout):
                while True:
                    current_state = await self.get_powered()
                    # None means the state could not be read (e.g. the adapter
                    # is gone); polling again will not help.
                    if current_state is None or current_state == new_state:
                        return current_state
                    await asyncio.sleep(0.1)
        except asyncio.TimeoutError:
            return current_state


async def _check_rfkill(adapter: MGMTBluetoothCtl) -> RFKillInfo:
    """Check if rfkill is blocked."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio_timeout(MAX_RFKILL_TIME):
            return await loop.run_in_executor(None, rfkill_list_bluetooth, adapter)
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "Checking rfkill for %s timed out after %s seconds!",
            adapter.name,
            MAX_RFKILL_TIME,
        )

    return RFKillInfo(None, None, None)


async def _unblock_rfkill(adapter: MGMTBluetoothCtl, rfkill_idx: int) -> bool:
    """Try to unblock an adapter."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio_timeout(MAX_RFKILL_TIME):
            return await loop.run_in_executor(None, rfkill_unblock, adapter, rfkill_idx)
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "Unblocking rfkill for %s with idx:%s timed out after %s seconds!",
            adapter.name,
            rfkill_idx,
            MAX_RFKILL_TIME,
        )

    return False


async def _check_or_unblock_rfkill(adapter: MGMTBluetoothCtl) -> bool:
    """Check if rfkill is blocked, and try to unblock if possible.

    Returns False if the adapter is blocked or the state
    could not be determined.
    """
    rfkill_info = await _check_rfkill(adapter)
    if rfkill_info.idx is None:
        _LOGGER.debug(
            "Could not determine rfkill_idx of %s: %s", adapter.name, rfkill_info
        )
        return True

    _LOGGER.debug("rfkill_idx of %s is %s", adapter.name, rfkill_info.idx)

    if rfkill_info.hard_block:
        _LOGGER.warning(
            "Bluetooth adapter %s is hard blocked by rfkill; hardware reboot required: %s",
            adapter.name,
            rfkill_info,
        )
        return False

    if not rfkill_info.soft_block:
        _LOGGER.debug(
            "Bluetooth adapter %s is NOT soft blocked by rfkill: %s",
            adapter.name,
            rfkill_info,
        )
        return True

    _LOGGER.debug(
        "Bluetooth adapter %s is soft blocked by rfkill; trying to unblock",
        adapter.name,
    )
    await _unblock_rfkill(adapter, rfkill_info.idx)

    # The kernel does not clear the rfkill block synchronously. A single fixed
    # wait is both wasteful when the block clears quickly and too short on slow
    # systems (Pi/HA), where the adapter is still reported blocked after the
    # wait and is then falsely declared "could not be unblocked". Poll instead:
    # return as soon as the block clears, re-checking every
    # RFKILL_UNBLOCK_POLL_INTERVAL seconds, with the whole poll bounded by
    # RFKILL_UNBLOCK_GRACE_TIME of wall-clock time so the worst case stays
    # capped regardless of how long each re-check takes.
    #
    # This is NOT a busy wait: each iteration sleeps for
    # RFKILL_UNBLOCK_POLL_INTERVAL seconds with `await asyncio.sleep(...)`, and
    # `_check_rfkill` runs in an executor under its own timeout, so the event
    # loop is yielded for the entire duration of the poll.
    with suppress(asyncio.TimeoutError):
        async with asyncio_timeout(RFKILL_UNBLOCK_GRACE_TIME):
            while True:
                rfkill_info = await _check_rfkill(adapter)
                # Require an explicit unblocked reading. A timed-out check
                # returns RFKillInfo(None, None, None); `not None` is truthy, so
                # treating None as "unblocked" would falsely report success on an
                # unknown state. Keep polling until both blocks are explicitly
                # False (or the grace expires and we report failure below).
                if rfkill_info.soft_block is False and rfkill_info.hard_block is False:
                    _LOGGER.debug(
                        "Bluetooth adapter %s was successfully unblocked",
                        adapter.name,
                    )
                    return True
                _LOGGER.debug(
                    "Waiting %ss for kernel to catch up after rfkill unblock of %s",
                    RFKILL_UNBLOCK_POLL_INTERVAL,
                    adapter.name,
                )
                await asyncio.sleep(RFKILL_UNBLOCK_POLL_INTERVAL)

    _LOGGER.warning(
        "Bluetooth adapter %s is blocked by rfkill and could not be unblocked",
        adapter.name,
    )
    return False


async def recover_adapter(hci: int, mac: str, gone_silent: bool = False) -> bool:
    """Reset the bluetooth adapter."""
    return (await recover_adapter_with_result(hci, mac, gone_silent)).recovered


async def recover_adapter_with_result(
    hci: int, mac: str, gone_silent: bool = False
) -> AdapterRecoveryResult:
    """Reset the bluetooth adapter and report the name it ended up under."""
    mac = mac.upper()
    hci_name = f"hci{hci}"
    _LOGGER.debug(
        "Attempting to recover bluetooth adapter %s with mac address %s (gone_silent=%s)",
        hci_name,
        mac,
        gone_silent,
    )
    async with _get_adapter(hci_name, mac) as adapter:
        if (
            not adapter
            or adapter.idx is None
            or adapter.hci_name is None
            or adapter.mac is None
        ):
            _LOGGER.warning(
                "Could not find adapter with mac address %s or %s", mac, hci_name
            )
            return AdapterRecoveryResult(False, None)

        if adapter.hci_name != hci_name:
            hci_name = adapter.hci_name
            _LOGGER.warning(
                "Adapter with mac address %s has moved to %s", mac, hci_name
            )

        if adapter.mac != mac:
            mac = adapter.mac
            _LOGGER.warning(
                "Adapter with name %s mac address resolved to %s", hci_name, mac
            )

        if not await _check_or_unblock_rfkill(adapter):
            _LOGGER.warning(
                "rfkill has blocked %s, and could not be unblocked", adapter.name
            )

        power_cycle_ok = await _power_cycle_adapter(adapter)
        # If the adapter has not gone silent, a successful power cycle is enough.
        if power_cycle_ok and not gone_silent:
            # Give Dbus some time to catch up
            _LOGGER.debug(
                "Waiting %ss for kernel and Dbus to catch up after successful power cycle",
                DBUS_REGISTER_TIME,
            )
            await asyncio.sleep(DBUS_REGISTER_TIME)
            return AdapterRecoveryResult(True, hci_name)

        # The adapter has gone silent (or the power cycle failed), so escalate to
        # a USB reset. This may also move the adapter to a new hci number.
        usb_reset = await _usb_reset_adapter(adapter)
        if usb_reset is USBResetOutcome.NOT_APPLICABLE:
            # A USB reset is not applicable because the adapter is not a USB
            # device. A non-USB adapter (e.g. a built-in UART controller) can
            # only be recovered by the power cycle, so fall back to its result
            # rather than reporting a spurious failure.
            if not power_cycle_ok:
                return AdapterRecoveryResult(False, hci_name)
            _LOGGER.debug(
                "Adapter %s is not a USB device; relying on the successful "
                "power cycle for recovery",
                adapter.name,
            )
            await asyncio.sleep(DBUS_REGISTER_TIME)
            return AdapterRecoveryResult(True, hci_name)
        if usb_reset is USBResetOutcome.FAILED:
            return AdapterRecoveryResult(False, hci_name)

        # Give Dbus some time to catch up in case
        # the adapter is going to move to a new hci number.
        _LOGGER.debug(
            "Waiting %ss for kernel and Dbus to catch up after successful USB reset",
            DBUS_REGISTER_TIME,
        )
        await asyncio.sleep(DBUS_REGISTER_TIME)

    # We just did a USB reset which causes the adapter to disconnect and
    # re-enumerate (and possibly move to a different hci number), so wait for
    # it to reappear.
    return await _await_adapter_after_usb_reset(hci_name, mac)


async def _await_adapter_after_usb_reset(
    hci_name: str, mac: str
) -> AdapterRecoveryResult:
    """Wait for an adapter to reappear after a USB reset.

    A USB reset disconnects the adapter and triggers a re-enumeration that may
    also move it to a new hci number. On slower systems (Pi/Home Assistant) the
    re-enumeration plus BlueZ re-registration can take longer than a single
    DBUS_REGISTER_TIME wait, so poll for the adapter to reappear instead of
    reporting failure after a single lookup.

    Recovered once the adapter is back (and rfkill, if newly blocked, was
    cleared); not recovered if it never reappears or stays rfkill-blocked.
    """
    for attempt in range(1, POST_RESET_LOOKUP_ATTEMPTS + 1):
        async with _get_adapter(hci_name, mac) as adapter:
            if adapter and adapter.idx is not None and adapter.hci_name is not None:
                if adapter.hci_name != hci_name:
                    hci_name = adapter.hci_name
                    _LOGGER.warning(
                        "Adapter with mac address %s has moved to %s", mac, hci_name
                    )

                # After the reset, rfkill may be blocked so we need
                # to check and unblock it.
                if not await _check_or_unblock_rfkill(adapter):
                    _LOGGER.warning(
                        "rfkill has blocked %s, and could not be unblocked",
                        adapter.name,
                    )
                    return AdapterRecoveryResult(False, hci_name)

                return AdapterRecoveryResult(True, hci_name)

        if attempt < POST_RESET_LOOKUP_ATTEMPTS:
            _LOGGER.debug(
                "Adapter with mac address %s (%s) has not reappeared after the "
                "USB reset yet (attempt %s/%s); waiting %ss before retrying",
                mac,
                hci_name,
                attempt,
                POST_RESET_LOOKUP_ATTEMPTS,
                POST_RESET_LOOKUP_RETRY_TIME,
            )
            await asyncio.sleep(POST_RESET_LOOKUP_RETRY_TIME)

    _LOGGER.warning(
        "Could not find adapter with mac address %s or %s after USB reset",
        mac,
        hci_name,
    )
    return AdapterRecoveryResult(False, hci_name)


@asynccontextmanager
async def _get_adapter(
    hci_name: str, mac: str
) -> AsyncIterator[MGMTBluetoothCtl | None]:
    """Get the adapter."""
    name = f"{hci_name} [{mac}]"
    _LOGGER.debug("Attempting to power cycle bluetooth adapter %s", name)
    adapter = None
    try:
        adapter = MGMTBluetoothCtl(hci_name, mac, MGMT_PROTOCOL_TIMEOUT)
        await adapter.setup()
        _LOGGER.debug(
            "_get_adapter: %s (hci_name=%s) (mac=%s) (idx=%s)",
            name,
            adapter.hci_name,
            adapter.mac,
            adapter.idx,
        )
        if adapter.idx is not None:
            yield adapter
        else:
            yield None
    except btmgmt_socket.BluetoothSocketError as ex:
        _LOGGER.warning(
            "Getting Bluetooth adapter failed %s "
            "because the system cannot create a bluetooth socket: %s",
            name,
            ex,
        )
        yield None
    except asyncio.TimeoutError:
        # On Python 3.11+ asyncio.TimeoutError is an alias of the builtin
        # TimeoutError, which subclasses OSError, so this must precede the
        # OSError handler or the timeout-specific message is never emitted.
        _LOGGER.warning("Getting Bluetooth adapter %s failed due to timeout", name)
        yield None
    except OSError as ex:
        _LOGGER.warning("Getting Bluetooth adapter %s failed: %s", name, ex)
        yield None
    finally:
        if adapter:
            try:
                await adapter.close()
            except Exception as ex:  # noqa: BLE001
                _LOGGER.warning("Closing Bluetooth adapter %s failed: %s", name, ex)


async def _power_cycle_adapter(adapter: MGMTBluetoothCtl) -> bool:
    _LOGGER.debug("Attempting to power cycle bluetooth adapter %s", adapter.name)
    try:
        return await _execute_reset(adapter)
    except btmgmt_socket.BluetoothSocketError as ex:
        _LOGGER.warning(
            "Bluetooth adapter %s could not be reset "
            "because the system cannot create a bluetooth socket: %s",
            adapter.name,
            ex,
        )
        return False
    except asyncio.TimeoutError:
        # On Python 3.11+ asyncio.TimeoutError is an alias of the builtin
        # TimeoutError, which subclasses OSError, so this must precede the
        # OSError handler or the timeout-specific message is never emitted.
        _LOGGER.warning(
            "Bluetooth adapter %s could not be reset due to timeout after %s seconds",
            adapter.name,
            adapter.timeout,
        )
        return False
    except OSError as ex:
        _LOGGER.warning("Bluetooth adapter %s could not be reset: %s", adapter.name, ex)
        return False


def hci_name_to_number(hci_name: str) -> int:
    """Convert hci name to number."""
    return int(hci_name.removeprefix("hci"))


async def _usb_reset_adapter(adapter: MGMTBluetoothCtl) -> USBResetOutcome:
    """Reset the bluetooth adapter via USB.

    Returns an outcome describing whether a USB reset was applicable (the
    adapter is a USB device) and, if so, whether it succeeded. A non-USB
    adapter (e.g. a built-in UART controller) yields a not-applicable outcome.
    """
    hci = hci_name_to_number(adapter.require_hci_name)
    _LOGGER.debug("Executing USB reset for Bluetooth adapter hci%i", hci)
    dev = BluetoothDevice(hci)
    try:
        return (
            USBResetOutcome.SUCCEEDED
            if await dev.async_reset()
            else USBResetOutcome.FAILED
        )
    except NotAUSBDeviceError as ex:
        _LOGGER.debug(
            "hci%s is not a USB device while attempting USB reset: %s", hci, ex
        )
        return USBResetOutcome.NOT_APPLICABLE
    except FileNotFoundError as ex:
        _LOGGER.debug("hci%s not found while attempting USB reset: %s", hci, ex)
        return USBResetOutcome.NOT_APPLICABLE
    except PermissionError as ex:
        _LOGGER.info(
            "hci%s permission denied to %s while attempting USB reset: %s",
            hci,
            ex.filename,
            ex,
        )
        return USBResetOutcome.FAILED
    except Exception:
        _LOGGER.exception("Unexpected error while attempting USB reset of hci%s", hci)
        return USBResetOutcome.FAILED


async def _set_adapter_up_down(
    adapter: MGMTBluetoothCtl,
    sock: socket.socket,
    loop: asyncio.AbstractEventLoop,
    code: int,
    state: str,
) -> None:
    """Set the adapter up or down."""
    req_str = struct.pack("H", adapter.idx)
    request = array.array("b", req_str)
    _LOGGER.debug("Setting hci%i %s", adapter.idx, state)
    await loop.run_in_executor(None, ioctl, sock.fileno(), code, request[0])


async def _bounce_adapter_interface(
    adapter: MGMTBluetoothCtl, *, up: bool, down: bool
) -> None:
    """Bounce the adapter ex. hciconfig down/up."""
    loop = asyncio.get_running_loop()
    idx = adapter.require_idx
    sock = await loop.run_in_executor(None, raw_open, idx)
    try:
        _LOGGER.debug("Bouncing Bluetooth adapter hci%i", idx)
        if down:
            await _set_adapter_up_down(adapter, sock, loop, HCIDEVDOWN, "down")
            await asyncio.sleep(0.5)
        if up:
            await _set_adapter_up_down(adapter, sock, loop, HCIDEVUP, "up")
            await asyncio.sleep(0.5)
        _LOGGER.debug("Finished bouncing hci%i", adapter.idx)
    finally:
        await loop.run_in_executor(None, raw_close, sock)


@dataclass(frozen=True, slots=True)
class PreResetPowerState:
    """Power state read before a reset.

    ``timed_out`` is True only when the read timed out, which signals the
    caller to skip the power-off step: a timeout likely means the interface is
    frozen and will not respond to power commands, so the reset should proceed
    straight to bouncing the interface.
    """

    power_state: bool | None
    timed_out: bool


async def _read_power_state_for_reset(
    adapter: MGMTBluetoothCtl,
) -> PreResetPowerState:
    """Read the adapter power state before a reset."""
    try:
        return PreResetPowerState(await adapter.get_powered(), timed_out=False)
    except AttributeError as ex:
        _LOGGER.warning(
            "Could not determine the power state of the Bluetooth adapter %s: %s",
            adapter.name,
            ex,
        )
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "Could not determine the power state of the Bluetooth adapter %s due to timeout after %s seconds",
            adapter.name,
            adapter.timeout,
        )
        return PreResetPowerState(None, timed_out=True)
    except Exception:  # pylint: disable=broad-except
        # _LOGGER.exception already records the traceback, so no extra %s is needed.
        _LOGGER.exception(
            "Could not determine the power state of the Bluetooth adapter %s",
            adapter.name,
        )
    return PreResetPowerState(None, timed_out=False)


async def _bring_adapter_up(adapter: MGMTBluetoothCtl) -> bool:
    """Bring the adapter interface up after a successful power-on.

    Returns True if the interface ends up up (including when it is already up),
    False if it could not be brought up.
    """
    try:
        await _bounce_adapter_interface(adapter, down=False, up=True)
    except OSError as ex:
        if ex.errno == errno.EALREADY:
            _LOGGER.debug("Adapter %s is already up", adapter.name)
            return True
        _LOGGER.warning(
            "Could not bring up the Bluetooth adapter %s: %s", adapter.name, ex
        )
        return False
    except Exception as ex:  # noqa: BLE001
        _LOGGER.warning(
            "Could not bring up the Bluetooth adapter %s: %s", adapter.name, ex
        )
        return False

    return True


async def _execute_reset(adapter: MGMTBluetoothCtl) -> bool:
    """Execute the reset."""
    pre_reset = await _read_power_state_for_reset(adapter)
    power_state_before_reset = pre_reset.power_state

    # Do not attempt to power off if it timed out getting the power state
    # as it likely means the adapter interface is frozen and will not respond to
    # power off commands so we need to proceed to bounce the interface
    if not pre_reset.timed_out:
        try:
            await _execute_power_off(adapter, power_state_before_reset)
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "Could not reset the power state of the Bluetooth adapter %s due to timeout after %s seconds",
                adapter.name,
                adapter.timeout,
            )
        except Exception:
            _LOGGER.exception(
                "Could not reset the power state of the Bluetooth adapter %s",
                adapter.name,
            )

    try:
        await _bounce_adapter_interface(adapter, down=True, up=True)
    except Exception as ex:  # noqa: BLE001
        _LOGGER.warning(
            "Could not cycle the Bluetooth adapter %s: %s", adapter.name, ex
        )

    try:
        power_on_ok = await _execute_power_on(adapter, power_state_before_reset)
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "Could not reset the power state of the Bluetooth adapter %s due to timeout after %s seconds",
            adapter.name,
            adapter.timeout,
        )
        return False
    except Exception:
        _LOGGER.exception(
            "Could not reset the power state of the Bluetooth adapter %s", adapter.name
        )
        return False

    if not power_on_ok:
        return False

    return await _bring_adapter_up(adapter)


async def _execute_power_on(
    adapter: MGMTBluetoothCtl, power_state_before_reset: bool | None
) -> bool:
    """Execute the power off."""
    try:
        await adapter.set_powered(True)
    except AttributeError as ex:
        _LOGGER.warning(
            "Could not re-enable power after cycle of the Bluetooth adapter %s: %s",
            adapter.name,
            ex,
        )
        return False

    pstate_after = await adapter.wait_for_power_state(True, POWER_ON_TIME)

    # Check the state after the reset
    if pstate_after is True:
        if power_state_before_reset is False:
            _LOGGER.debug(
                "Bluetooth adapter %s successfully turned back ON", adapter.name
            )
        else:
            _LOGGER.debug(
                "Power state of bluetooth adapter %s is ON after power cycle",
                adapter.name,
            )
        return True

    if pstate_after is False:
        _LOGGER.warning(
            "Power state of bluetooth adapter %s is OFF after power cycle", adapter.name
        )
        return False

    _LOGGER.debug(
        "Power state of bluetooth adapter %s could not be determined after power cycle",
        adapter.name,
    )
    return False


async def _execute_power_off(
    adapter: MGMTBluetoothCtl, power_state_before_reset: bool | None
) -> bool:
    """Execute the power off."""
    if power_state_before_reset is True:
        _LOGGER.debug("Current power state of bluetooth adapter is ON.")
        try:
            powered_off_ok = await adapter.set_powered(False)
        except AttributeError as ex:
            _LOGGER.warning(
                "Could not power cycle the Bluetooth adapter %s: %s", adapter.name, ex
            )
            return False
        if not powered_off_ok:
            _LOGGER.warning(
                "The kernel rejected the request to power off the Bluetooth adapter %s",
                adapter.name,
            )
        # The caller bounces the interface either way, but a power cycle that
        # never de-powered the adapter is not the recovery the logs claim it is.
        # Say so here: otherwise the only trace is a later "power state is ON
        # after power cycle" debug line, which reads as success.
        pstate_after = await adapter.wait_for_power_state(False, POWER_OFF_TIME)
        if pstate_after is not False:
            _LOGGER.warning(
                "Bluetooth adapter %s did not power off within %s seconds (state: %s)",
                adapter.name,
                POWER_OFF_TIME,
                "still ON" if pstate_after else "unknown",
            )
    elif power_state_before_reset is False:
        _LOGGER.debug(
            "Current power state of bluetooth adapter %s is OFF, trying to turn it back ON",
            adapter.name,
        )
    else:
        _LOGGER.debug("Power state of bluetooth adapter could not be determined")
        return False

    return True


def raw_open(adapter_idx: int) -> socket.socket:
    """Create a bluetooth socket for a specific adapter."""
    sock = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI)
    sock.bind((adapter_idx,))
    return sock


def raw_close(bt_socket: socket.socket) -> None:
    """Close the bluetooth socket."""
    fd = bt_socket.detach()
    socket.close(fd)
