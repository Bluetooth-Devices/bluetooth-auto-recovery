"""Tests for the recover.py state machine."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time
from typing import cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from bluetooth_auto_recovery import recover
from bluetooth_auto_recovery.recover import (
    BluetoothMGMTProtocol,
    MGMTBluetoothCtl,
    RFKillInfo,
    hci_name_to_number,
    raw_close,
    raw_open,
    rfkill_list_bluetooth,
    rfkill_unblock,
)

from .conftest import adapter_cm, make_send_response

# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="pyric needs fcntl, POSIX only")
def test_rfkill_module_imports() -> None:
    # Real pyric, not a mock: "from pyric.utils import rfkill" fails because
    # pyric.utils sets __name__ = "utils", which left rfkill (and ioctl) as None.
    assert recover.rfkill is not None
    assert callable(recover.rfkill.rfkill_list)
    assert recover.rfkill.dpath


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl is POSIX only")
def test_ioctl_imports() -> None:
    assert callable(recover.ioctl)


@pytest.mark.skipif(sys.platform == "win32", reason="pyric and fcntl are POSIX only")
def test_rfkill_and_ioctl_import_in_fresh_interpreter() -> None:
    # A fresh interpreter, so nothing already imported can make a broken
    # "from pyric.utils import rfkill" succeed by accident.
    src = Path(recover.__file__).resolve().parents[1]
    code = (
        "from bluetooth_auto_recovery import recover; "
        "assert recover.rfkill is not None, 'rfkill'; "
        "assert callable(recover.rfkill.rfkill_list), 'rfkill_list'; "
        "assert callable(recover.ioctl), 'ioctl'"
    )
    env = {**os.environ, "PYTHONPATH": str(src)}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("name", "expected"),
    [("hci0", 0), ("hci1", 1), ("hci15", 15), ("hci255", 255)],
)
def test_hci_name_to_number(name: str, expected: int) -> None:
    assert hci_name_to_number(name) == expected


def test_rfkill_info_dataclass() -> None:
    info = RFKillInfo(soft_block=True, hard_block=False, idx=3)
    assert info.soft_block is True
    assert info.hard_block is False
    assert info.idx == 3


# ---------------------------------------------------------------------------
# rfkill_list_bluetooth
# ---------------------------------------------------------------------------


def test_rfkill_list_bluetooth_success(adapter: MGMTBluetoothCtl) -> None:
    rfkill_mod = MagicMock()
    rfkill_mod.rfkill_list.return_value = {
        "hci0": {"soft": True, "hard": False, "idx": 7}
    }
    with patch.object(recover, "rfkill", rfkill_mod):
        info = rfkill_list_bluetooth(adapter)
    assert info == RFKillInfo(soft_block=True, hard_block=False, idx=7)


@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError(),
        IndexError(),
        PermissionError(),
        UnicodeDecodeError("utf-8", b"", 0, 1, "bad"),
        RuntimeError("boom"),
    ],
)
def test_rfkill_list_bluetooth_handles_errors(
    adapter: MGMTBluetoothCtl, exc: Exception
) -> None:
    rfkill_mod = MagicMock()
    rfkill_mod.rfkill_list.side_effect = exc
    with patch.object(recover, "rfkill", rfkill_mod):
        info = rfkill_list_bluetooth(adapter)
    assert info == RFKillInfo(None, None, None)


def test_rfkill_list_bluetooth_adapter_not_in_results(
    adapter: MGMTBluetoothCtl,
) -> None:
    rfkill_mod = MagicMock()
    rfkill_mod.rfkill_list.return_value = {
        "hci9": {"soft": False, "hard": False, "idx": 1}
    }
    with patch.object(recover, "rfkill", rfkill_mod):
        info = rfkill_list_bluetooth(adapter)
    assert info == RFKillInfo(None, None, None)


# ---------------------------------------------------------------------------
# rfkill_unblock
# ---------------------------------------------------------------------------


def test_rfkill_unblock_success(adapter: MGMTBluetoothCtl) -> None:
    rfkill_mod = MagicMock()
    rfkill_mod.dpath = "/dev/rfkill"
    rfkh_mod = MagicMock()
    rfkh_mod.rfkill_event.return_value = b"event"
    with (
        patch.object(recover, "rfkill", rfkill_mod),
        patch.object(recover, "rfkh", rfkh_mod),
        patch("pathlib.Path.open", MagicMock()),
    ):
        assert rfkill_unblock(adapter, 7) is True


def test_rfkill_unblock_failure(adapter: MGMTBluetoothCtl) -> None:
    rfkill_mod = MagicMock()
    rfkill_mod.dpath = "/dev/rfkill"
    with (
        patch.object(recover, "rfkill", rfkill_mod),
        patch("pathlib.Path.open", side_effect=OSError("nope")),
    ):
        assert rfkill_unblock(adapter, 7) is False


# ---------------------------------------------------------------------------
# MGMTBluetoothCtl basics
# ---------------------------------------------------------------------------


def test_name_property(adapter: MGMTBluetoothCtl) -> None:
    assert adapter.name == "hci0 [AA:BB:CC:DD:EE:FF] (0)"


@pytest.mark.asyncio
async def test_close_closes_protocol() -> None:
    ctl = MGMTBluetoothCtl("hci0", "AA:BB:CC:DD:EE:FF", 5)
    protocol = MagicMock()
    ctl.protocol = cast("BluetoothMGMTProtocol | None", protocol)
    ctl.sock = MagicMock()
    await ctl.close()
    await ctl.close()
    # The protocol owns the socket, so only it closes it.
    protocol.close.assert_called_once_with()
    assert ctl.protocol is None
    assert ctl.sock is None


def test_require_protocol_raises_before_setup() -> None:
    ctl = MGMTBluetoothCtl("hci0", "AA:BB:CC:DD:EE:FF", 5)
    with pytest.raises(RuntimeError, match="setup\\(\\) has not been called"):
        _ = ctl._require_protocol


def test_require_idx_raises_before_discovery() -> None:
    ctl = MGMTBluetoothCtl("hci0", "AA:BB:CC:DD:EE:FF", 5)
    with pytest.raises(RuntimeError, match="controller index not discovered"):
        _ = ctl.require_idx


def test_require_hci_name_raises_before_discovery() -> None:
    ctl = MGMTBluetoothCtl("hci0", "AA:BB:CC:DD:EE:FF", 5)
    with pytest.raises(RuntimeError, match="hci_name not discovered"):
        _ = ctl.require_hci_name


@pytest.mark.asyncio
async def test_get_powered(adapter: MGMTBluetoothCtl) -> None:
    response = MagicMock()
    response.event_frame.status.value = 0x00
    response.cmd_response_frame.current_settings.get.return_value = True
    cast("AsyncMock", adapter.protocol).send.return_value = response
    assert await adapter.get_powered() is True


@pytest.mark.asyncio
async def test_get_powered_error_status(adapter: MGMTBluetoothCtl) -> None:
    # An error reply has no response frame; the state is unknown.
    response = MagicMock()
    response.event_frame.status.value = 0x11  # InvalidIndex
    response.cmd_response_frame = None
    cast("AsyncMock", adapter.protocol).send.return_value = response
    assert await adapter.get_powered() is None


@pytest.mark.asyncio
async def test_get_powered_no_idx(adapter: MGMTBluetoothCtl) -> None:
    adapter.idx = None
    assert await adapter.get_powered() is None


@pytest.mark.asyncio
async def test_set_powered_success(adapter: MGMTBluetoothCtl) -> None:
    cast("AsyncMock", adapter.protocol).send.return_value = make_send_response(
        status=0x00
    )
    assert await adapter.set_powered(True) is True


@pytest.mark.asyncio
async def test_set_powered_failure(adapter: MGMTBluetoothCtl) -> None:
    cast("AsyncMock", adapter.protocol).send.return_value = make_send_response(
        status=0x01
    )
    assert await adapter.set_powered(True) is False


@pytest.mark.asyncio
async def test_wait_for_power_state_reaches_target(adapter: MGMTBluetoothCtl) -> None:
    with patch.object(adapter, "get_powered", AsyncMock(return_value=True)):
        assert await adapter.wait_for_power_state(True, 1) is True


@pytest.mark.asyncio
async def test_wait_for_power_state_times_out(adapter: MGMTBluetoothCtl) -> None:
    with patch.object(adapter, "get_powered", AsyncMock(return_value=False)):
        # Never reaches True -> returns last observed state on timeout.
        assert await adapter.wait_for_power_state(True, 0.05) is False


@pytest.mark.asyncio
async def test_wait_for_power_state_stops_when_state_unreadable(
    adapter: MGMTBluetoothCtl,
) -> None:
    # An error reply returns at once; polling a gone adapter again won't help.
    get_powered = AsyncMock(return_value=None)
    with patch.object(adapter, "get_powered", get_powered):
        assert await adapter.wait_for_power_state(True, 1) is None
    get_powered.assert_awaited_once()


# ---------------------------------------------------------------------------
# MGMTBluetoothCtl._find_controller
# ---------------------------------------------------------------------------


def _ctl() -> MGMTBluetoothCtl:
    ctl = MGMTBluetoothCtl("hci0", "AA:BB:CC:DD:EE:FF", 5)
    ctl.protocol = AsyncMock()
    return ctl


@pytest.mark.asyncio
async def test_find_controller_match_by_mac_from_hci() -> None:
    ctl = _ctl()
    adapters = {
        "hci0": {"dev_id": 0, "name": "hci0", "bdaddr": "AA:BB:CC:DD:EE:FF"},
    }
    with patch.object(recover, "get_adapters_from_hci", return_value=adapters):
        await ctl._find_controller()
    assert ctl.idx == 0
    assert ctl.hci_name == "hci0"
    assert ctl.mac == "AA:BB:CC:DD:EE:FF"
    cast("AsyncMock", ctl.protocol).send.assert_not_called()


@pytest.mark.asyncio
async def test_find_controller_match_by_name_from_hci() -> None:
    ctl = _ctl()
    adapters = {
        "hci0": {"dev_id": 3, "name": "hci0", "bdaddr": "11:22:33:44:55:66"},
    }
    with patch.object(recover, "get_adapters_from_hci", return_value=adapters):
        await ctl._find_controller()
    # MAC did not match, but the hci name did.
    assert ctl.idx == 3
    assert ctl.hci_name == "hci0"
    assert ctl.mac == "11:22:33:44:55:66"


@pytest.mark.asyncio
async def test_find_controller_match_by_mac_via_controller_info() -> None:
    ctl = _ctl()
    idx_response = MagicMock()
    idx_response.event_frame.status.value = 0x00
    idx_response.cmd_response_frame.num_controllers = 1
    setattr(idx_response.cmd_response_frame, "controller_index[i]", [5])

    info_response = MagicMock()
    info_response.event_frame.status.value = 0x00
    info_response.cmd_response_frame.address = "aa:bb:cc:dd:ee:ff"

    cast("AsyncMock", ctl.protocol).send = AsyncMock(
        side_effect=[idx_response, info_response]
    )
    with patch.object(recover, "get_adapters_from_hci", return_value={}):
        await ctl._find_controller()
    assert ctl.idx == 5
    assert ctl.hci_name == "hci5"
    assert ctl.mac == "AA:BB:CC:DD:EE:FF"


@pytest.mark.asyncio
async def test_find_controller_skips_controller_info_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctl = _ctl()
    idx_response = MagicMock()
    idx_response.event_frame.status.value = 0x00
    idx_response.cmd_response_frame.num_controllers = 2
    setattr(idx_response.cmd_response_frame, "controller_index[i]", [3, 5])

    # Controller 3 went away after the index list was read.
    gone = MagicMock()
    gone.event_frame.status.value = 0x11  # InvalidIndex
    gone.cmd_response_frame = None
    info_response = MagicMock()
    info_response.event_frame.status.value = 0x00
    info_response.cmd_response_frame.address = "aa:bb:cc:dd:ee:ff"

    cast("AsyncMock", ctl.protocol).send = AsyncMock(
        side_effect=[idx_response, gone, info_response]
    )
    with (
        caplog.at_level(logging.DEBUG, logger=recover.__name__),
        patch.object(recover, "get_adapters_from_hci", return_value={}),
    ):
        await ctl._find_controller()
    assert ctl.idx == 5
    assert 3 not in ctl.presented_list
    assert "Skipping controller idx 3" in caplog.text


@pytest.mark.asyncio
async def test_find_controller_fallback_by_hci_number() -> None:
    ctl = _ctl()
    idx_response = MagicMock()
    idx_response.event_frame.status.value = 0x00
    idx_response.cmd_response_frame.num_controllers = 1
    setattr(idx_response.cmd_response_frame, "controller_index[i]", [0])

    info_response = MagicMock()
    info_response.event_frame.status.value = 0x00
    # MAC differs from expected, so it falls back to matching by hci number 0.
    info_response.cmd_response_frame.address = "99:99:99:99:99:99"

    cast("AsyncMock", ctl.protocol).send = AsyncMock(
        side_effect=[idx_response, info_response]
    )
    with patch.object(recover, "get_adapters_from_hci", return_value={}):
        await ctl._find_controller()
    assert ctl.idx == 0
    assert ctl.hci_name == "hci0"
    assert ctl.mac == "99:99:99:99:99:99"


@pytest.mark.asyncio
async def test_find_controller_index_list_error_status() -> None:
    ctl = _ctl()
    idx_response = MagicMock()
    idx_response.event_frame.status.value = 0x01  # non-success
    cast("AsyncMock", ctl.protocol).send = AsyncMock(return_value=idx_response)
    with patch.object(recover, "get_adapters_from_hci", return_value={}):
        await ctl._find_controller()
    assert ctl.idx is None


@pytest.mark.asyncio
async def test_find_controller_no_controllers() -> None:
    ctl = _ctl()
    idx_response = MagicMock()
    idx_response.event_frame.status.value = 0x00
    idx_response.cmd_response_frame.num_controllers = 0
    cast("AsyncMock", ctl.protocol).send = AsyncMock(return_value=idx_response)
    with patch.object(recover, "get_adapters_from_hci", return_value={}):
        await ctl._find_controller()
    assert ctl.idx is None


@pytest.mark.asyncio
async def test_find_controller_hci_adapters_present_but_no_match() -> None:
    ctl = _ctl()
    # Two adapters from hci, none matching the expected mac or hci name, so
    # both hci-based loops must run to completion and fall through to the
    # controller index list query.
    adapters = {
        "hci1": {"dev_id": 1, "name": "hci1", "bdaddr": "11:11:11:11:11:11"},
        "hci2": {"dev_id": 2, "name": "hci2", "bdaddr": "22:22:22:22:22:22"},
    }
    idx_response = MagicMock()
    idx_response.event_frame.status.value = 0x00
    idx_response.cmd_response_frame.num_controllers = 0
    cast("AsyncMock", ctl.protocol).send = AsyncMock(return_value=idx_response)
    with patch.object(recover, "get_adapters_from_hci", return_value=adapters):
        await ctl._find_controller()
    assert ctl.idx is None
    cast("AsyncMock", ctl.protocol).send.assert_awaited_once_with(
        "ReadControllerIndexList", None
    )


@pytest.mark.asyncio
async def test_find_controller_no_fallback_when_hci_number_absent() -> None:
    ctl = _ctl()
    idx_response = MagicMock()
    idx_response.event_frame.status.value = 0x00
    idx_response.cmd_response_frame.num_controllers = 1
    setattr(idx_response.cmd_response_frame, "controller_index[i]", [5])

    info_response = MagicMock()
    info_response.event_frame.status.value = 0x00
    # MAC differs and the only presented controller is index 5, while the
    # expected hci name resolves to index 0 — so the hci-number fallback misses.
    info_response.cmd_response_frame.address = "99:99:99:99:99:99"

    cast("AsyncMock", ctl.protocol).send = AsyncMock(
        side_effect=[idx_response, info_response]
    )
    with patch.object(recover, "get_adapters_from_hci", return_value={}):
        await ctl._find_controller()
    assert ctl.idx is None


# ---------------------------------------------------------------------------
# _check_rfkill / _unblock_rfkill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_rfkill_success(adapter: MGMTBluetoothCtl) -> None:
    info = RFKillInfo(soft_block=False, hard_block=False, idx=2)
    with patch.object(recover, "rfkill_list_bluetooth", return_value=info):
        assert await recover._check_rfkill(adapter) == info


@pytest.mark.asyncio
async def test_check_rfkill_timeout(adapter: MGMTBluetoothCtl) -> None:
    # asyncio_timeout wraps the executor call; force it to expire fast.
    with (
        patch.object(
            recover, "rfkill_list_bluetooth", side_effect=lambda a: _block_forever()
        ),
        patch.object(recover, "MAX_RFKILL_TIME", 0.01),
    ):
        result = await recover._check_rfkill(adapter)
    assert result == RFKillInfo(None, None, None)


def _block_forever() -> RFKillInfo:
    time.sleep(0.2)
    return RFKillInfo(None, None, None)


@pytest.mark.asyncio
async def test_unblock_rfkill_success(adapter: MGMTBluetoothCtl) -> None:
    with patch.object(recover, "rfkill_unblock", return_value=True):
        assert await recover._unblock_rfkill(adapter, 3) is True


@pytest.mark.asyncio
async def test_unblock_rfkill_timeout(adapter: MGMTBluetoothCtl) -> None:
    # asyncio_timeout wraps the executor call; force it to expire fast.
    with (
        patch.object(
            recover, "rfkill_unblock", side_effect=lambda a, idx: _block_forever()
        ),
        patch.object(recover, "MAX_RFKILL_TIME", 0.01),
    ):
        assert await recover._unblock_rfkill(adapter, 3) is False


# ---------------------------------------------------------------------------
# _check_or_unblock_rfkill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_or_unblock_idx_none(adapter: MGMTBluetoothCtl) -> None:
    with patch.object(
        recover, "_check_rfkill", AsyncMock(return_value=RFKillInfo(None, None, None))
    ):
        assert await recover._check_or_unblock_rfkill(adapter) is True


@pytest.mark.asyncio
async def test_check_or_unblock_hard_block(adapter: MGMTBluetoothCtl) -> None:
    info = RFKillInfo(soft_block=False, hard_block=True, idx=1)
    with patch.object(recover, "_check_rfkill", AsyncMock(return_value=info)):
        assert await recover._check_or_unblock_rfkill(adapter) is False


@pytest.mark.asyncio
async def test_check_or_unblock_not_soft_blocked(adapter: MGMTBluetoothCtl) -> None:
    info = RFKillInfo(soft_block=False, hard_block=False, idx=1)
    with patch.object(recover, "_check_rfkill", AsyncMock(return_value=info)):
        assert await recover._check_or_unblock_rfkill(adapter) is True


@pytest.mark.asyncio
async def test_check_or_unblock_soft_block_then_clear(
    adapter: MGMTBluetoothCtl,
) -> None:
    blocked = RFKillInfo(soft_block=True, hard_block=False, idx=1)
    cleared = RFKillInfo(soft_block=False, hard_block=False, idx=1)
    with (
        patch.object(
            recover, "_check_rfkill", AsyncMock(side_effect=[blocked, cleared])
        ),
        patch.object(recover, "_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover._check_or_unblock_rfkill(adapter) is True


@pytest.mark.asyncio
async def test_check_or_unblock_soft_block_still_blocked(
    adapter: MGMTBluetoothCtl,
) -> None:
    blocked = RFKillInfo(soft_block=True, hard_block=False, idx=1)
    # Block never clears -> the poll runs until the wall-clock grace expires and
    # then reports failure. Shrink the grace so the real timeout fires fast.
    with (
        patch.object(recover, "_check_rfkill", AsyncMock(return_value=blocked)),
        patch.object(recover, "_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "RFKILL_UNBLOCK_GRACE_TIME", 0.05),
    ):
        assert await recover._check_or_unblock_rfkill(adapter) is False


@pytest.mark.asyncio
async def test_check_or_unblock_soft_block_clears_on_later_attempt(
    adapter: MGMTBluetoothCtl,
) -> None:
    """A block that clears on the second poll re-check still succeeds.

    The side-effect sequence is initial check (blocked) -> first poll re-check
    (still blocked) -> second poll re-check (cleared), so the block clears on
    the second re-check. The old single fixed-wait implementation would have
    reported failure here; polling tolerates the late unblock.
    """
    blocked = RFKillInfo(soft_block=True, hard_block=False, idx=1)
    cleared = RFKillInfo(soft_block=False, hard_block=False, idx=1)
    check = AsyncMock(side_effect=[blocked, blocked, cleared])
    with (
        patch.object(recover, "_check_rfkill", check),
        patch.object(recover, "_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover._check_or_unblock_rfkill(adapter) is True
    # initial check + 2 poll re-checks (clears on the second)
    assert check.await_count == 3


# ---------------------------------------------------------------------------
# _power_cycle_adapter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_power_cycle_success(adapter: MGMTBluetoothCtl) -> None:
    with patch.object(recover, "_execute_reset", AsyncMock(return_value=True)):
        assert await recover._power_cycle_adapter(adapter) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        recover.btmgmt_socket.BluetoothSocketError("no socket"),
        OSError("io"),
        asyncio.TimeoutError(),
    ],
)
async def test_power_cycle_handles_errors(
    adapter: MGMTBluetoothCtl, exc: Exception
) -> None:
    with patch.object(recover, "_execute_reset", AsyncMock(side_effect=exc)):
        assert await recover._power_cycle_adapter(adapter) is False


@pytest.mark.asyncio
async def test_power_cycle_timeout_logs_timeout_message(
    adapter: MGMTBluetoothCtl, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch.object(
            recover, "_execute_reset", AsyncMock(side_effect=asyncio.TimeoutError())
        ),
        caplog.at_level(logging.WARNING),
    ):
        assert await recover._power_cycle_adapter(adapter) is False
    assert "due to timeout" in caplog.text


# ---------------------------------------------------------------------------
# _usb_reset_adapter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_usb_reset_success(adapter: MGMTBluetoothCtl) -> None:
    dev = MagicMock()
    dev.async_reset = AsyncMock(return_value=True)
    with patch.object(recover, "BluetoothDevice", return_value=dev):
        outcome = await recover._usb_reset_adapter(adapter)
    assert outcome is recover.USBResetOutcome.SUCCEEDED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        PermissionError(2, "denied", "/dev/foo"),
        RuntimeError("unexpected"),
    ],
)
async def test_usb_reset_handles_errors(
    adapter: MGMTBluetoothCtl, exc: Exception
) -> None:
    dev = MagicMock()
    dev.async_reset = AsyncMock(side_effect=exc)
    with patch.object(recover, "BluetoothDevice", return_value=dev):
        outcome = await recover._usb_reset_adapter(adapter)
    # A USB reset was attempted but failed.
    assert outcome is recover.USBResetOutcome.FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        recover.NotAUSBDeviceError(),
        FileNotFoundError(),
    ],
)
async def test_usb_reset_not_applicable(
    adapter: MGMTBluetoothCtl, exc: Exception
) -> None:
    # A non-USB adapter (no USB device behind the hci) is "not applicable" —
    # distinct from an attempted-but-failed USB reset.
    dev = MagicMock()
    dev.async_reset = AsyncMock(side_effect=exc)
    with patch.object(recover, "BluetoothDevice", return_value=dev):
        outcome = await recover._usb_reset_adapter(adapter)
    assert outcome is recover.USBResetOutcome.NOT_APPLICABLE


# ---------------------------------------------------------------------------
# _execute_power_on
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_power_on_success(adapter: MGMTBluetoothCtl) -> None:
    with (
        patch.object(adapter, "set_powered", AsyncMock(return_value=True)),
        patch.object(adapter, "wait_for_power_state", AsyncMock(return_value=True)),
    ):
        assert (
            await recover._execute_power_on(adapter, power_state_before_reset=False)
            is True
        )


@pytest.mark.asyncio
async def test_execute_power_on_was_already_on(adapter: MGMTBluetoothCtl) -> None:
    # power_state_before_reset is True: takes the "is ON after power cycle" branch.
    with (
        patch.object(adapter, "set_powered", AsyncMock(return_value=True)),
        patch.object(adapter, "wait_for_power_state", AsyncMock(return_value=True)),
    ):
        assert (
            await recover._execute_power_on(adapter, power_state_before_reset=True)
            is True
        )


@pytest.mark.asyncio
async def test_execute_power_on_state_false(adapter: MGMTBluetoothCtl) -> None:
    with (
        patch.object(adapter, "set_powered", AsyncMock(return_value=True)),
        patch.object(adapter, "wait_for_power_state", AsyncMock(return_value=False)),
    ):
        assert (
            await recover._execute_power_on(adapter, power_state_before_reset=True)
            is False
        )


@pytest.mark.asyncio
async def test_execute_power_on_state_unknown(adapter: MGMTBluetoothCtl) -> None:
    with (
        patch.object(adapter, "set_powered", AsyncMock(return_value=True)),
        patch.object(adapter, "wait_for_power_state", AsyncMock(return_value=None)),
    ):
        assert (
            await recover._execute_power_on(adapter, power_state_before_reset=True)
            is False
        )


@pytest.mark.asyncio
async def test_execute_power_on_set_powered_attribute_error(
    adapter: MGMTBluetoothCtl,
) -> None:
    with patch.object(
        adapter, "set_powered", AsyncMock(side_effect=AttributeError("gone"))
    ):
        assert (
            await recover._execute_power_on(adapter, power_state_before_reset=True)
            is False
        )


# ---------------------------------------------------------------------------
# _execute_power_off
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_power_off_when_on(adapter: MGMTBluetoothCtl) -> None:
    set_powered = AsyncMock(return_value=True)
    with (
        patch.object(adapter, "set_powered", set_powered),
        patch.object(adapter, "wait_for_power_state", AsyncMock(return_value=False)),
    ):
        assert (
            await recover._execute_power_off(adapter, power_state_before_reset=True)
            is True
        )
    set_powered.assert_awaited_once_with(False)


@pytest.mark.asyncio
async def test_execute_power_off_kernel_rejects(
    adapter: MGMTBluetoothCtl, caplog: pytest.LogCaptureFixture
) -> None:
    """A rejected SetPowered(False) is warned about instead of being discarded."""
    with (
        patch.object(adapter, "set_powered", AsyncMock(return_value=False)),
        patch.object(adapter, "wait_for_power_state", AsyncMock(return_value=False)),
        caplog.at_level(logging.WARNING),
    ):
        assert (
            await recover._execute_power_off(adapter, power_state_before_reset=True)
            is True
        )
    assert "kernel rejected the request to power off" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pstate_after", "expected"), [(True, "still ON"), (None, "unknown")]
)
async def test_execute_power_off_never_confirms(
    adapter: MGMTBluetoothCtl,
    caplog: pytest.LogCaptureFixture,
    pstate_after: bool | None,
    expected: str,
) -> None:
    """An adapter that never reports OFF is warned about, not silently cycled."""
    with (
        patch.object(adapter, "set_powered", AsyncMock(return_value=True)),
        patch.object(
            adapter, "wait_for_power_state", AsyncMock(return_value=pstate_after)
        ),
        caplog.at_level(logging.WARNING),
    ):
        assert (
            await recover._execute_power_off(adapter, power_state_before_reset=True)
            is True
        )
    assert "did not power off within" in caplog.text
    assert expected in caplog.text


@pytest.mark.asyncio
async def test_execute_power_off_when_off(adapter: MGMTBluetoothCtl) -> None:
    set_powered = AsyncMock()
    with patch.object(adapter, "set_powered", set_powered):
        assert (
            await recover._execute_power_off(adapter, power_state_before_reset=False)
            is True
        )
    set_powered.assert_not_called()


@pytest.mark.asyncio
async def test_execute_power_off_unknown_state(adapter: MGMTBluetoothCtl) -> None:
    set_powered = AsyncMock()
    with patch.object(adapter, "set_powered", set_powered):
        assert (
            await recover._execute_power_off(adapter, power_state_before_reset=None)
            is False
        )


@pytest.mark.asyncio
async def test_execute_power_off_attribute_error(adapter: MGMTBluetoothCtl) -> None:
    with patch.object(
        adapter, "set_powered", AsyncMock(side_effect=AttributeError("gone"))
    ):
        assert (
            await recover._execute_power_off(adapter, power_state_before_reset=True)
            is False
        )


# ---------------------------------------------------------------------------
# _set_adapter_up_down / _bounce_adapter_interface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_adapter_up_down_passes_low_byte(adapter: MGMTBluetoothCtl) -> None:
    adapter.idx = 0
    sock = MagicMock()
    sock.fileno.return_value = 9
    loop = asyncio.get_running_loop()
    with patch.object(recover, "ioctl") as mock_ioctl:
        await recover._set_adapter_up_down(adapter, sock, loop, recover.HCIDEVUP, "up")
    mock_ioctl.assert_called_once_with(9, recover.HCIDEVUP, 0)


@pytest.mark.asyncio
async def test_bounce_adapter_interface_down_then_up(adapter: MGMTBluetoothCtl) -> None:
    sock = MagicMock()
    calls: list[str] = []

    async def fake_set(_adapter, _sock, _loop, code, state):
        calls.append(state)

    with (
        patch.object(recover, "raw_open", return_value=sock),
        patch.object(recover, "raw_close") as mock_close,
        patch.object(recover, "_set_adapter_up_down", side_effect=fake_set),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        await recover._bounce_adapter_interface(adapter, up=True, down=True)

    assert calls == ["down", "up"]
    mock_close.assert_called_once_with(sock)


@pytest.mark.asyncio
async def test_bounce_adapter_interface_up_only(adapter: MGMTBluetoothCtl) -> None:
    sock = MagicMock()
    calls: list[str] = []

    async def fake_set(_adapter, _sock, _loop, code, state):
        calls.append(state)

    with (
        patch.object(recover, "raw_open", return_value=sock),
        patch.object(recover, "raw_close"),
        patch.object(recover, "_set_adapter_up_down", side_effect=fake_set),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        await recover._bounce_adapter_interface(adapter, up=True, down=False)

    assert calls == ["up"]


@pytest.mark.asyncio
async def test_bounce_adapter_interface_down_only(adapter: MGMTBluetoothCtl) -> None:
    sock = MagicMock()
    calls: list[str] = []

    async def fake_set(_adapter, _sock, _loop, code, state):
        calls.append(state)

    with (
        patch.object(recover, "raw_open", return_value=sock),
        patch.object(recover, "raw_close"),
        patch.object(recover, "_set_adapter_up_down", side_effect=fake_set),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        await recover._bounce_adapter_interface(adapter, up=False, down=True)

    assert calls == ["down"]


# ---------------------------------------------------------------------------
# _execute_reset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_reset_happy_path(adapter: MGMTBluetoothCtl) -> None:
    with (
        patch.object(adapter, "get_powered", AsyncMock(return_value=True)),
        patch.object(recover, "_execute_power_off", AsyncMock(return_value=True)),
        patch.object(recover, "_bounce_adapter_interface", AsyncMock()),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=True)),
    ):
        assert await recover._execute_reset(adapter) is True


@pytest.mark.asyncio
async def test_execute_reset_power_on_fails(adapter: MGMTBluetoothCtl) -> None:
    with (
        patch.object(adapter, "get_powered", AsyncMock(return_value=True)),
        patch.object(recover, "_execute_power_off", AsyncMock(return_value=True)),
        patch.object(recover, "_bounce_adapter_interface", AsyncMock()),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=False)),
    ):
        assert await recover._execute_reset(adapter) is False


@pytest.mark.asyncio
async def test_execute_reset_skips_power_off_on_timeout(
    adapter: MGMTBluetoothCtl,
) -> None:
    power_off = AsyncMock(return_value=True)
    with (
        patch.object(
            adapter, "get_powered", AsyncMock(side_effect=asyncio.TimeoutError())
        ),
        patch.object(recover, "_execute_power_off", power_off),
        patch.object(recover, "_bounce_adapter_interface", AsyncMock()),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=True)),
    ):
        assert await recover._execute_reset(adapter) is True
    # Frozen adapter: power off must be skipped.
    power_off.assert_not_called()


@pytest.mark.asyncio
async def test_execute_reset_final_bounce_already_up(adapter: MGMTBluetoothCtl) -> None:
    async def bounce(_adapter, *, down, up):
        if down is False and up is True:
            raise OSError(errno.EALREADY, "already up")

    with (
        patch.object(adapter, "get_powered", AsyncMock(return_value=True)),
        patch.object(recover, "_execute_power_off", AsyncMock(return_value=True)),
        patch.object(recover, "_bounce_adapter_interface", side_effect=bounce),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=True)),
    ):
        assert await recover._execute_reset(adapter) is True


@pytest.mark.asyncio
async def test_execute_reset_final_bounce_oserror(adapter: MGMTBluetoothCtl) -> None:
    async def bounce(_adapter, *, down, up):
        if down is False and up is True:
            raise OSError(errno.EIO, "io error")

    with (
        patch.object(adapter, "get_powered", AsyncMock(return_value=True)),
        patch.object(recover, "_execute_power_off", AsyncMock(return_value=True)),
        patch.object(recover, "_bounce_adapter_interface", side_effect=bounce),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=True)),
    ):
        assert await recover._execute_reset(adapter) is False


@pytest.mark.asyncio
async def test_execute_reset_final_bounce_unexpected_error(
    adapter: MGMTBluetoothCtl,
) -> None:
    # A non-OSError raised by the final bounce is swallowed and fails the reset.
    async def bounce(_adapter, *, down, up):
        if down is False and up is True:
            msg = "boom"
            raise RuntimeError(msg)

    with (
        patch.object(adapter, "get_powered", AsyncMock(return_value=True)),
        patch.object(recover, "_execute_power_off", AsyncMock(return_value=True)),
        patch.object(recover, "_bounce_adapter_interface", side_effect=bounce),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=True)),
    ):
        assert await recover._execute_reset(adapter) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [AttributeError("gone"), RuntimeError("unexpected")])
async def test_execute_reset_get_powered_error_continues(
    adapter: MGMTBluetoothCtl, exc: Exception
) -> None:
    # If reading the initial power state fails (but does not time out), the reset
    # still proceeds: power-off is attempted, then bounce + power-on decide.
    power_off = AsyncMock(return_value=True)
    with (
        patch.object(adapter, "get_powered", AsyncMock(side_effect=exc)),
        patch.object(recover, "_execute_power_off", power_off),
        patch.object(recover, "_bounce_adapter_interface", AsyncMock()),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=True)),
    ):
        assert await recover._execute_reset(adapter) is True
    power_off.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [asyncio.TimeoutError(), RuntimeError("boom")])
async def test_execute_reset_power_off_error_is_swallowed(
    adapter: MGMTBluetoothCtl, exc: Exception
) -> None:
    # Failures while powering off are swallowed; the reset proceeds to bounce/power-on.
    with (
        patch.object(adapter, "get_powered", AsyncMock(return_value=True)),
        patch.object(recover, "_execute_power_off", AsyncMock(side_effect=exc)),
        patch.object(recover, "_bounce_adapter_interface", AsyncMock()),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=True)),
    ):
        assert await recover._execute_reset(adapter) is True


@pytest.mark.asyncio
async def test_execute_reset_first_bounce_error_is_swallowed(
    adapter: MGMTBluetoothCtl,
) -> None:
    # The down/up bounce before power-on is best-effort: a failure does not abort.
    async def bounce(_adapter, *, down, up):
        if down is True:
            raise OSError(errno.EIO, "io error")

    with (
        patch.object(adapter, "get_powered", AsyncMock(return_value=True)),
        patch.object(recover, "_execute_power_off", AsyncMock(return_value=True)),
        patch.object(recover, "_bounce_adapter_interface", side_effect=bounce),
        patch.object(recover, "_execute_power_on", AsyncMock(return_value=True)),
    ):
        assert await recover._execute_reset(adapter) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [asyncio.TimeoutError(), RuntimeError("boom")])
async def test_execute_reset_power_on_error_fails(
    adapter: MGMTBluetoothCtl, exc: Exception
) -> None:
    # A timeout or unexpected error while powering back on fails the reset.
    with (
        patch.object(adapter, "get_powered", AsyncMock(return_value=True)),
        patch.object(recover, "_execute_power_off", AsyncMock(return_value=True)),
        patch.object(recover, "_bounce_adapter_interface", AsyncMock()),
        patch.object(recover, "_execute_power_on", AsyncMock(side_effect=exc)),
    ):
        assert await recover._execute_reset(adapter) is False


# ---------------------------------------------------------------------------
# raw_open / raw_close
# ---------------------------------------------------------------------------


def test_raw_open_binds_adapter() -> None:
    sock = MagicMock()
    with patch.object(recover.socket, "socket", return_value=sock) as mock_socket:
        result = raw_open(2)
    mock_socket.assert_called_once()
    sock.bind.assert_called_once_with((2,))
    assert result is sock


def test_raw_close_detaches_and_closes() -> None:
    sock = MagicMock()
    sock.detach.return_value = 11
    with patch.object(recover.socket, "close") as mock_close:
        raw_close(sock)
    sock.detach.assert_called_once()
    mock_close.assert_called_once_with(11)


# ---------------------------------------------------------------------------
# _get_adapter context manager
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_adapter_yields_resolved_adapter() -> None:
    ctl = MagicMock()
    ctl.idx = 0
    ctl.hci_name = "hci0"
    ctl.mac = "AA:BB:CC:DD:EE:FF"
    ctl.setup = AsyncMock()
    ctl.close = AsyncMock()
    with patch.object(recover, "MGMTBluetoothCtl", return_value=ctl):
        async with recover._get_adapter("hci0", "AA:BB:CC:DD:EE:FF") as got:
            assert got is ctl
    ctl.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_adapter_yields_none_when_idx_missing() -> None:
    ctl = MagicMock()
    ctl.idx = None
    ctl.setup = AsyncMock()
    ctl.close = AsyncMock()
    with patch.object(recover, "MGMTBluetoothCtl", return_value=ctl):
        async with recover._get_adapter("hci0", "AA:BB:CC:DD:EE:FF") as got:
            assert got is None
    ctl.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        recover.btmgmt_socket.BluetoothSocketError("no socket"),
        OSError("io"),
        asyncio.TimeoutError(),
    ],
)
async def test_get_adapter_yields_none_on_setup_error(exc: Exception) -> None:
    ctl = MagicMock()
    ctl.setup = AsyncMock(side_effect=exc)
    ctl.close = AsyncMock()
    with patch.object(recover, "MGMTBluetoothCtl", return_value=ctl):
        async with recover._get_adapter("hci0", "AA:BB:CC:DD:EE:FF") as got:
            assert got is None


@pytest.mark.asyncio
async def test_get_adapter_timeout_logs_timeout_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctl = MagicMock()
    ctl.setup = AsyncMock(side_effect=asyncio.TimeoutError())
    ctl.close = AsyncMock()
    with (
        patch.object(recover, "MGMTBluetoothCtl", return_value=ctl),
        caplog.at_level(logging.WARNING),
    ):
        async with recover._get_adapter("hci0", "AA:BB:CC:DD:EE:FF") as got:
            assert got is None
    assert "due to timeout" in caplog.text


@pytest.mark.asyncio
async def test_get_adapter_close_failure_is_swallowed() -> None:
    # A failure closing the adapter in the finally block must not propagate.
    ctl = MagicMock()
    ctl.idx = 0
    ctl.hci_name = "hci0"
    ctl.mac = "AA:BB:CC:DD:EE:FF"
    ctl.setup = AsyncMock()
    ctl.close = AsyncMock(side_effect=OSError("close failed"))
    with patch.object(recover, "MGMTBluetoothCtl", return_value=ctl):
        async with recover._get_adapter("hci0", "AA:BB:CC:DD:EE:FF") as got:
            assert got is ctl
    ctl.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_adapter_skips_close_when_construction_fails() -> None:
    # If the adapter is never constructed, the finally block must not try to
    # close a None adapter.
    with patch.object(recover, "MGMTBluetoothCtl", side_effect=OSError("no socket")):
        async with recover._get_adapter("hci0", "AA:BB:CC:DD:EE:FF") as got:
            assert got is None


# ---------------------------------------------------------------------------
# BluetoothMGMTProtocol
# ---------------------------------------------------------------------------


def _make_protocol() -> BluetoothMGMTProtocol:
    return BluetoothMGMTProtocol(5, MagicMock())


def _reply(params: bytes = b"") -> bytes:
    """Build a CommandComplete message, the only kind the reader copies."""
    return struct.pack("<HHH", 0x0001, 0, len(params)) + params


_REPLY = _reply()


def _reading_protocol(*recv_results: object) -> BluetoothMGMTProtocol:
    """Build a connected protocol whose socket returns the given recv results.

    Each result is a bytes message, an exception to raise, or 0 for EOF.
    """
    sock = MagicMock()
    sock.fileno.return_value = 99
    results = iter(recv_results)

    def recv_into(buffer: bytearray) -> int:
        result = next(results)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, int):
            return result
        assert isinstance(result, bytes)
        buffer[: len(result)] = result
        return len(result)

    sock.recv_into.side_effect = recv_into
    proto = BluetoothMGMTProtocol(5, sock)
    proto.loop = MagicMock()
    proto.start_reading()
    # A command is waiting, so reply events are handed to data_received.
    proto.future = asyncio.get_running_loop().create_future()
    return proto


@pytest.mark.asyncio
async def test_protocol_start_reading_registers_one_reader() -> None:
    proto = _reading_protocol()
    assert proto.connected
    cast("MagicMock", proto.sock).setblocking.assert_called_once_with(False)
    loop = cast("MagicMock", proto.loop)
    loop.add_reader.assert_called_once_with(99, proto._read_ready)


@pytest.mark.asyncio
async def test_protocol_read_ready_handles_queued_messages_in_one_wakeup() -> None:
    proto = _reading_protocol(_reply(b"1"), _reply(b"22"), _REPLY, BlockingIOError())
    with patch.object(proto, "data_received") as data_received:
        proto._read_ready()
    assert data_received.call_args_list == [
        call(_reply(b"1")),
        call(_reply(b"22")),
        call(_REPLY),
    ]
    assert proto.connected


@pytest.mark.asyncio
async def test_protocol_read_ready_stops_at_bound() -> None:
    bound = recover._MAX_READS_PER_WAKEUP
    proto = _reading_protocol(*([_REPLY] * (bound + 5)))
    with patch.object(proto, "data_received") as data_received:
        proto._read_ready()
    assert data_received.call_count == bound
    assert cast("MagicMock", proto.sock).recv_into.call_count == bound
    # The rest stays queued for the next wake-up; the socket stays open.
    assert proto.connected


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [BlockingIOError(), InterruptedError()])
async def test_protocol_read_ready_stops_when_queue_empty(exc: Exception) -> None:
    proto = _reading_protocol(exc)
    with patch.object(proto, "data_received") as data_received:
        proto._read_ready()
    data_received.assert_not_called()
    assert proto.connected
    cast("MagicMock", proto.loop).remove_reader.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [0, OSError(errno.ENETDOWN, "down")])
async def test_protocol_read_ready_eof_or_error_tears_down_once(
    result: object,
) -> None:
    proto = _reading_protocol(_REPLY, result)
    assert proto.future is not None
    with (
        patch.object(recover.btmgmt_socket, "close") as mock_close,
        patch.object(proto, "data_received"),
    ):
        proto._read_ready()
        # A later failure after teardown does nothing.
        proto._fail(OSError("again"))
    assert not proto.connected
    cast("MagicMock", proto.loop).remove_reader.assert_called_once_with(99)
    mock_close.assert_called_once_with(proto.sock)
    # A command waiting for its reply fails now instead of timing out.
    with pytest.raises(recover.btmgmt_socket.BluetoothSocketError):
        proto.future.result()


@pytest.mark.asyncio
async def test_protocol_read_ready_error_with_no_pending_command(
    caplog: pytest.LogCaptureFixture,
) -> None:
    proto = _reading_protocol(OSError(errno.ENETDOWN, "down"))
    proto.future = None
    with patch.object(recover.btmgmt_socket, "close"):
        proto._read_ready()
    assert not proto.connected
    assert "connection lost: [Errno" in caplog.text


@pytest.mark.asyncio
async def test_protocol_read_ready_skips_messages_that_cannot_be_replies() -> None:
    proto = _reading_protocol(
        struct.pack("<HHH", 0x0012, 0, 0),  # DEVICE_FOUND
        struct.pack("<HHH", 0x0101, 0, 0),  # low byte matches, high byte does not
        b"\x01",  # shorter than a header
        BlockingIOError(),
    )
    with patch.object(proto, "data_received") as data_received:
        proto._read_ready()
    data_received.assert_not_called()


@pytest.mark.asyncio
async def test_protocol_read_ready_skips_replies_with_no_pending_command() -> None:
    proto = _reading_protocol(_REPLY, _REPLY, BlockingIOError())
    proto.future = None
    with patch.object(proto, "data_received") as data_received:
        proto._read_ready()
    data_received.assert_not_called()
    assert cast("MagicMock", proto.sock).recv_into.call_count == 3


@pytest.mark.asyncio
async def test_protocol_read_ready_skips_malformed_replies(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The header says 4 parameter bytes but only 1 arrived, and the reverse.
    short = struct.pack("<HHH", 0x0001, 0, 4) + b"1"
    long = _REPLY + b"extra"
    proto = _reading_protocol(short, long, BlockingIOError())
    with (
        caplog.at_level(logging.WARNING, logger=recover.__name__),
        patch.object(proto, "data_received") as data_received,
    ):
        proto._read_ready()
    data_received.assert_not_called()
    assert proto.connected
    assert caplog.text.count("Ignoring malformed Bluetooth management reply") == 2


@pytest.mark.asyncio
async def test_protocol_read_ready_fails_fast_when_processing_raises() -> None:
    proto = _reading_protocol(_REPLY, _REPLY)
    future = proto.future
    assert future is not None
    with (
        patch.object(recover.btmgmt_socket, "close") as mock_close,
        patch.object(proto, "data_received", side_effect=RuntimeError("boom")),
    ):
        proto._read_ready()
    # The rest of the queue is abandoned and the waiting command fails now.
    assert cast("MagicMock", proto.sock).recv_into.call_count == 1
    assert not proto.connected
    mock_close.assert_called_once_with(proto.sock)
    with pytest.raises(recover.btmgmt_socket.BluetoothSocketError):
        future.result()


@pytest.mark.asyncio
async def test_protocol_close_fails_waiting_command() -> None:
    proto = _reading_protocol()
    future = proto.future
    assert future is not None
    with patch.object(recover.btmgmt_socket, "close"):
        assert proto.close() is True
    # An explicit close fails the waiting command now instead of timing out.
    with pytest.raises(recover.btmgmt_socket.BluetoothSocketError):
        future.result()


@pytest.mark.asyncio
async def test_protocol_close_closes_socket_when_remove_reader_raises() -> None:
    proto = _reading_protocol()
    cast("MagicMock", proto.loop).remove_reader.side_effect = RuntimeError("closed")
    with (
        patch.object(recover.btmgmt_socket, "close") as mock_close,
        pytest.raises(RuntimeError, match="closed"),
    ):
        proto.close()
    mock_close.assert_called_once_with(proto.sock)
    assert not proto.connected


@pytest.mark.asyncio
async def test_protocol_eof_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    proto = _reading_protocol(0)
    with patch.object(recover.btmgmt_socket, "close"):
        proto._read_ready()
    assert "socket closed by the kernel" in caplog.text


@pytest.mark.asyncio
async def test_protocol_close_uses_cached_fd() -> None:
    proto = _reading_protocol()
    # Once the socket is closed elsewhere, fileno() returns -1.
    cast("MagicMock", proto.sock).fileno.return_value = -1
    with patch.object(recover.btmgmt_socket, "close"):
        assert proto.close() is True
    cast("MagicMock", proto.loop).remove_reader.assert_called_once_with(99)


@pytest.mark.asyncio
async def test_protocol_close_is_idempotent() -> None:
    proto = _reading_protocol()
    with patch.object(recover.btmgmt_socket, "close") as mock_close:
        assert proto.close() is True
        assert proto.close() is False
    cast("MagicMock", proto.loop).remove_reader.assert_called_once_with(99)
    mock_close.assert_called_once_with(proto.sock)


@pytest.mark.asyncio
async def test_protocol_close_before_start_does_nothing() -> None:
    proto = _make_protocol()
    with patch.object(recover.btmgmt_socket, "close") as mock_close:
        assert proto.close() is False
    mock_close.assert_not_called()


@pytest.mark.asyncio
async def test_protocol_data_received_resolves_future() -> None:
    proto = _make_protocol()
    loop = asyncio.get_running_loop()
    proto.future = loop.create_future()
    response = MagicMock()
    proto._opcode = response.event_frame.command_opcode
    with patch.object(recover.btmgmt_protocol, "reader", return_value=response):
        proto.data_received(b"payload")
    assert proto.future.result() is response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_code", "status"),
    [(0x0002, 0x0A), (0x0001, 0x11)],
    ids=["command_status_busy", "command_complete_invalid_index"],
)
async def test_protocol_data_received_resolves_error_replies(
    event_code: int, status: int
) -> None:
    # Error replies carry no response frame but must still resolve the
    # waiting command with their status instead of leaving it to time out.
    proto = _make_protocol()
    proto.future = asyncio.get_running_loop().create_future()
    proto._opcode = recover.btmgmt_protocol.Commands.SetPowered
    reply = struct.pack(
        "<HHHHB",
        event_code,
        0,
        3,
        recover.btmgmt_protocol.Commands.SetPowered.value,
        status,
    )
    proto.data_received(reply)
    response = proto.future.result()
    assert response.cmd_response_frame is None
    assert response.event_frame.status.value == status


@pytest.mark.asyncio
async def test_protocol_data_received_ignores_reply_to_other_command() -> None:
    proto = _make_protocol()
    proto.future = asyncio.get_running_loop().create_future()
    proto._opcode = recover.btmgmt_protocol.Commands.ReadControllerInformation
    # A late reply to an earlier SetPowered must not resolve this command.
    reply = struct.pack(
        "<HHHHBI",
        0x0001,
        0,
        7,
        recover.btmgmt_protocol.Commands.SetPowered.value,
        0,
        0,
    )
    proto.data_received(reply)
    assert not proto.future.done()


@pytest.mark.asyncio
async def test_protocol_data_received_ignores_value_error() -> None:
    proto = _make_protocol()
    loop = asyncio.get_running_loop()
    proto.future = loop.create_future()
    with patch.object(
        recover.btmgmt_protocol, "reader", side_effect=ValueError("bad event")
    ):
        proto.data_received(b"payload")
    # Malformed event must not crash or resolve the pending future.
    assert not proto.future.done()


@pytest.mark.asyncio
async def test_protocol_send_when_not_connected_raises() -> None:
    proto = _make_protocol()
    with (
        patch.object(recover.btmgmt_protocol, "command", return_value=[]),
        pytest.raises(recover.btmgmt_socket.BluetoothSocketError),
    ):
        await proto.send("ReadControllerIndexList", None)


@pytest.mark.asyncio
async def test_protocol_send_writes_to_socket_directly() -> None:
    proto = _make_protocol()
    proto.connected = True
    frame = MagicMock()
    frame.octets = b"data"
    with patch.object(recover.btmgmt_protocol, "command", return_value=[frame]):
        task = asyncio.ensure_future(proto.send("SetPowered", 0, 1))
        await asyncio.sleep(0)
        assert proto.future is not None
        proto.future.set_result("RESPONSE")
        result = await task
    cast("MagicMock", proto.sock).send.assert_called_once_with(b"data")
    assert result == "RESPONSE"


@pytest.mark.asyncio
async def test_protocol_send_times_out() -> None:
    proto = _make_protocol()
    proto.timeout = 0.01
    proto.connected = True
    frame = MagicMock()
    frame.octets = b"data"
    with (
        patch.object(recover.btmgmt_protocol, "command", return_value=[frame]),
        pytest.raises(asyncio.TimeoutError),
    ):
        await proto.send("ReadControllerInformation", 0)


@pytest.mark.asyncio
async def test_protocol_timeout_future_sets_exception() -> None:
    proto = _make_protocol()
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    proto._timeout_future(fut)
    with pytest.raises(asyncio.TimeoutError):
        fut.result()


@pytest.mark.asyncio
async def test_protocol_data_received_without_pending_future() -> None:
    proto = _make_protocol()
    proto.future = None
    # With no pending future, incoming data is parsed and discarded silently.
    proto.data_received(b"payload")
    assert proto.future is None


@pytest.mark.asyncio
async def test_protocol_timeout_future_noop_when_already_done() -> None:
    proto = _make_protocol()
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    sentinel = MagicMock()
    fut.set_result(sentinel)
    # An already-resolved future must not have a timeout exception set on it.
    proto._timeout_future(fut)
    assert fut.result() is sentinel


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="needs AF_UNIX socketpair")
async def test_protocol_end_to_end_reply_behind_event_flood() -> None:
    """A command reply queued behind a burst of events still resolves."""
    ours, kernel = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    for sock in (ours, kernel):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    proto = BluetoothMGMTProtocol(5, ours)
    proto.start_reading()
    mgmt = recover.btmgmt_protocol
    command = b"".join(
        frame.octets for frame in mgmt.command("ReadControllerIndexList", None) if frame
    )
    # DEVICE_FOUND events, then the CommandComplete for ReadControllerIndexList:
    # status 0, one controller, index 0.
    event = struct.pack("<HHH", mgmt.Events.DeviceFoundEvent.value, 0, 14) + bytes(14)
    reply = struct.pack(
        "<HHHHBHH",
        mgmt.Events.CommandCompleteEvent.value,
        0xFFFF,
        7,
        mgmt.Commands.ReadControllerIndexList.value,
        0,
        1,
        0,
    )
    burst = recover._MAX_READS_PER_WAKEUP * 2 + 3
    try:
        task = asyncio.ensure_future(proto.send("ReadControllerIndexList", None))
        await asyncio.sleep(0)
        assert kernel.recv(64) == command
        for _ in range(burst):
            kernel.send(event)
        kernel.send(reply)
        response = await task
        assert response.cmd_response_frame.num_controllers == 1
    finally:
        proto.close()
        kernel.close()
    assert ours.fileno() == -1
    assert not proto.connected


# ---------------------------------------------------------------------------
# MGMTBluetoothCtl.setup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_success() -> None:
    ctl = MGMTBluetoothCtl("hci0", "AA:BB:CC:DD:EE:FF", 5)
    sock = MagicMock()
    sock.fileno.return_value = 42
    loop = asyncio.get_running_loop()
    with (
        patch.object(recover.btmgmt_socket, "open", return_value=sock),
        patch.object(loop, "add_reader") as add_reader,
        patch.object(recover.MGMTBluetoothCtl, "_find_controller", AsyncMock()),
    ):
        await ctl.setup()
    assert ctl.sock is sock
    assert isinstance(ctl.protocol, BluetoothMGMTProtocol)
    assert ctl.protocol.connected
    add_reader.assert_called_once_with(42, ctl.protocol._read_ready)


@pytest.mark.asyncio
async def test_setup_closes_socket_when_reader_fails() -> None:
    ctl = MGMTBluetoothCtl("hci0", "AA:BB:CC:DD:EE:FF", 5)
    sock = MagicMock()
    loop = asyncio.get_running_loop()
    with (
        patch.object(recover.btmgmt_socket, "open", return_value=sock),
        patch.object(loop, "add_reader", side_effect=OSError("bad fd")),
        patch.object(recover.btmgmt_socket, "close") as mock_close,
        pytest.raises(OSError, match="bad fd"),
    ):
        await ctl.setup()
    mock_close.assert_called_once_with(sock)
    assert ctl.sock is None
    assert ctl.protocol is None


# ---------------------------------------------------------------------------
# recover_adapter — top-level state machine
# ---------------------------------------------------------------------------


def _resolved_adapter() -> MagicMock:
    ctl = MagicMock()
    ctl.idx = 0
    ctl.hci_name = "hci0"
    ctl.mac = "AA:BB:CC:DD:EE:FF"
    ctl.name = "hci0 [AA:BB:CC:DD:EE:FF] (0)"
    return ctl


@pytest.mark.asyncio
async def test_recover_adapter_not_found() -> None:
    with patch.object(recover, "_get_adapter", return_value=adapter_cm(None)):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is False


@pytest.mark.asyncio
async def test_recover_adapter_power_cycle_success() -> None:
    ctl = _resolved_adapter()
    with (
        patch.object(recover, "_get_adapter", return_value=adapter_cm(ctl)),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=True)),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        # Power cycle succeeds and the adapter has not gone silent: short-circuits True.
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is True


@pytest.mark.asyncio
async def test_recover_adapter_usb_reset_path() -> None:
    first = _resolved_adapter()
    second = _resolved_adapter()
    with (
        patch.object(
            recover,
            "_get_adapter",
            side_effect=[adapter_cm(first), adapter_cm(second)],
        ),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=False)),
        patch.object(
            recover,
            "_usb_reset_adapter",
            AsyncMock(return_value=recover.USBResetOutcome.SUCCEEDED),
        ),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is True


@pytest.mark.asyncio
async def test_recover_adapter_usb_reset_fails() -> None:
    ctl = _resolved_adapter()
    with (
        patch.object(recover, "_get_adapter", return_value=adapter_cm(ctl)),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=False)),
        patch.object(
            recover,
            "_usb_reset_adapter",
            AsyncMock(return_value=recover.USBResetOutcome.FAILED),
        ),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is False


@pytest.mark.asyncio
async def test_recover_adapter_gone_silent_forces_usb_reset() -> None:
    first = _resolved_adapter()
    second = _resolved_adapter()
    power_cycle = AsyncMock(return_value=True)
    usb_reset = AsyncMock(return_value=recover.USBResetOutcome.SUCCEEDED)
    with (
        patch.object(
            recover,
            "_get_adapter",
            side_effect=[adapter_cm(first), adapter_cm(second)],
        ),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", power_cycle),
        patch.object(recover, "_usb_reset_adapter", usb_reset),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        # gone_silent=True: even a successful power cycle still triggers a USB reset.
        assert (
            await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF", gone_silent=True)
            is True
        )
    usb_reset.assert_awaited_once()


@pytest.mark.asyncio
async def test_recover_adapter_gone_silent_non_usb_power_cycle_ok() -> None:
    # gone_silent forces a USB reset, but the adapter is not a USB device
    # (USB reset is not applicable). The power cycle succeeded, so a non-USB
    # adapter is still recovered and recover_adapter must report success.
    ctl = _resolved_adapter()
    with (
        patch.object(recover, "_get_adapter", return_value=adapter_cm(ctl)),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=True)),
        patch.object(
            recover,
            "_usb_reset_adapter",
            AsyncMock(return_value=recover.USBResetOutcome.NOT_APPLICABLE),
        ),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert (
            await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF", gone_silent=True)
            is True
        )


@pytest.mark.asyncio
async def test_recover_adapter_non_usb_power_cycle_failed() -> None:
    # USB reset not applicable AND the power cycle failed: nothing recovered
    # the adapter, so recover_adapter must report failure.
    ctl = _resolved_adapter()
    with (
        patch.object(recover, "_get_adapter", return_value=adapter_cm(ctl)),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=False)),
        patch.object(
            recover,
            "_usb_reset_adapter",
            AsyncMock(return_value=recover.USBResetOutcome.NOT_APPLICABLE),
        ),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is False


@pytest.mark.asyncio
async def test_recover_adapter_second_lookup_fails() -> None:
    first = _resolved_adapter()
    calls = {"n": 0}

    def get_adapter(*_args: object, **_kwargs: object) -> object:
        calls["n"] += 1
        # First lookup (pre-reset) resolves; every post-reset lookup misses.
        return adapter_cm(first if calls["n"] == 1 else None)

    with (
        patch.object(recover, "_get_adapter", side_effect=get_adapter),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=False)),
        patch.object(
            recover,
            "_usb_reset_adapter",
            AsyncMock(return_value=recover.USBResetOutcome.SUCCEEDED),
        ),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        # USB reset succeeded but the adapter never reappears: every retry
        # misses, so recovery is reported as failed only after exhausting them.
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is False

    # Pre-reset lookup + one lookup per post-reset attempt.
    assert calls["n"] == 1 + recover.POST_RESET_LOOKUP_ATTEMPTS


@pytest.mark.asyncio
async def test_recover_adapter_second_lookup_succeeds_after_retry() -> None:
    # The adapter re-enumerates slowly after the USB reset: the first two
    # post-reset lookups miss, then it reappears and recovery succeeds.
    first = _resolved_adapter()
    second = _resolved_adapter()
    sleep = AsyncMock()
    with (
        patch.object(
            recover,
            "_get_adapter",
            side_effect=[
                adapter_cm(first),
                adapter_cm(None),
                adapter_cm(None),
                adapter_cm(second),
            ],
        ),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=False)),
        patch.object(recover, "_usb_reset_adapter", AsyncMock(return_value=True)),
        patch.object(recover.asyncio, "sleep", sleep),
    ):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is True

    # Exact sleep sequence: the post-USB-reset DBUS_REGISTER_TIME wait, then one
    # POST_RESET_LOOKUP_RETRY_TIME wait per missed lookup (two misses here)
    # before the adapter is found on the third attempt.
    assert sleep.await_args_list == [
        call(recover.DBUS_REGISTER_TIME),
        call(recover.POST_RESET_LOOKUP_RETRY_TIME),
        call(recover.POST_RESET_LOOKUP_RETRY_TIME),
    ]


@pytest.mark.asyncio
async def test_recover_adapter_handles_moved_hci_and_resolved_mac() -> None:
    # Adapter reports a different hci number and MAC than requested.
    ctl = MagicMock()
    ctl.idx = 1
    ctl.hci_name = "hci1"
    ctl.mac = "11:22:33:44:55:66"
    ctl.name = "hci1 [11:22:33:44:55:66] (1)"
    with (
        patch.object(recover, "_get_adapter", return_value=adapter_cm(ctl)),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=True)),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is True


@pytest.mark.asyncio
async def test_recover_adapter_first_rfkill_block_is_non_fatal() -> None:
    # A failed rfkill unblock before the power cycle only warns; it does not abort.
    ctl = _resolved_adapter()
    with (
        patch.object(recover, "_get_adapter", return_value=adapter_cm(ctl)),
        patch.object(
            recover, "_check_or_unblock_rfkill", AsyncMock(return_value=False)
        ),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=True)),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is True


@pytest.mark.asyncio
async def test_recover_adapter_post_reset_rfkill_blocked() -> None:
    first = _resolved_adapter()
    second = _resolved_adapter()
    with (
        patch.object(
            recover,
            "_get_adapter",
            side_effect=[adapter_cm(first), adapter_cm(second)],
        ),
        # Passes the first rfkill check, fails the post-reset one.
        patch.object(
            recover,
            "_check_or_unblock_rfkill",
            AsyncMock(side_effect=[True, False]),
        ),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=False)),
        patch.object(
            recover,
            "_usb_reset_adapter",
            AsyncMock(return_value=recover.USBResetOutcome.SUCCEEDED),
        ),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is False


@pytest.mark.asyncio
async def test_recover_adapter_post_reset_moved_hci() -> None:
    # The USB reset moves the adapter to a new hci number: the post-reset
    # lookup resolves it under hci1, and recovery still succeeds.
    first = _resolved_adapter()
    moved = MagicMock()
    moved.idx = 1
    moved.hci_name = "hci1"
    moved.mac = "AA:BB:CC:DD:EE:FF"
    moved.name = "hci1 [AA:BB:CC:DD:EE:FF] (1)"
    with (
        patch.object(
            recover,
            "_get_adapter",
            side_effect=[adapter_cm(first), adapter_cm(moved)],
        ),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=False)),
        patch.object(recover, "_usb_reset_adapter", AsyncMock(return_value=True)),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        assert await recover.recover_adapter(0, "AA:BB:CC:DD:EE:FF") is True


@pytest.mark.asyncio
async def test_recover_adapter_with_result_not_found() -> None:
    with patch.object(recover, "_get_adapter", return_value=adapter_cm(None)):
        result = await recover.recover_adapter_with_result(0, "AA:BB:CC:DD:EE:FF")
    assert result == recover.AdapterRecoveryResult(False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("power_cycle_ok", "usb_reset", "recovered"),
    [
        (True, None, True),
        (False, recover.USBResetOutcome.FAILED, False),
    ],
    ids=["recovered", "reset_failed"],
)
async def test_recover_adapter_with_result_already_moved(
    power_cycle_ok: bool,
    usb_reset: recover.USBResetOutcome | None,
    recovered: bool,
) -> None:
    # The kernel already moved the adapter before recovery started; the new
    # name is reported even when recovery fails.
    ctl = _resolved_adapter()
    ctl.idx = 1
    ctl.hci_name = "hci1"
    with (
        patch.object(recover, "_get_adapter", return_value=adapter_cm(ctl)),
        patch.object(recover, "_check_or_unblock_rfkill", AsyncMock(return_value=True)),
        patch.object(
            recover, "_power_cycle_adapter", AsyncMock(return_value=power_cycle_ok)
        ),
        patch.object(recover, "_usb_reset_adapter", AsyncMock(return_value=usb_reset)),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        result = await recover.recover_adapter_with_result(0, "AA:BB:CC:DD:EE:FF")
    assert result == recover.AdapterRecoveryResult(recovered, "hci1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reappears", "rfkill_cleared", "expected"),
    [
        pytest.param(True, True, (True, "hci1"), id="recovered"),
        pytest.param(True, False, (False, "hci1"), id="rfkill_blocked"),
        pytest.param(False, True, (False, "hci0"), id="never_reappears"),
    ],
)
async def test_recover_adapter_with_result_moved_by_usb_reset(
    reappears: bool, rfkill_cleared: bool, expected: tuple[bool, str]
) -> None:
    first = _resolved_adapter()
    moved = _resolved_adapter()
    moved.idx = 1
    moved.hci_name = "hci1"
    after_reset = (
        [adapter_cm(moved)]
        if reappears
        else [adapter_cm(None) for _ in range(recover.POST_RESET_LOOKUP_ATTEMPTS)]
    )
    with (
        patch.object(
            recover, "_get_adapter", side_effect=[adapter_cm(first), *after_reset]
        ),
        patch.object(
            recover,
            "_check_or_unblock_rfkill",
            AsyncMock(side_effect=[True, rfkill_cleared]),
        ),
        patch.object(recover, "_power_cycle_adapter", AsyncMock(return_value=False)),
        patch.object(
            recover,
            "_usb_reset_adapter",
            AsyncMock(return_value=recover.USBResetOutcome.SUCCEEDED),
        ),
        patch.object(recover.asyncio, "sleep", AsyncMock()),
    ):
        result = await recover.recover_adapter_with_result(0, "AA:BB:CC:DD:EE:FF")
    assert result == recover.AdapterRecoveryResult(*expected)
