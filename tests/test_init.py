from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bluetooth_auto_recovery
from bluetooth_auto_recovery import recover

# Capture the package-level wrapper before any test rebinds the name on the
# package module (test_recover_adapter rebinds it).
_RECOVER_ADAPTER_WRAPPER = bluetooth_auto_recovery.recover_adapter
_RECOVER_ADAPTER_WITH_RESULT_WRAPPER = (
    bluetooth_auto_recovery.recover_adapter_with_result
)


def test_init():
    """Test the init function."""
    assert bluetooth_auto_recovery


@pytest.mark.asyncio
async def test_recover_adapter():
    """Test the recover_adapter function."""
    assert bluetooth_auto_recovery.recover_adapter is not recover.recover_adapter

    with patch("bluetooth_auto_recovery.recover.recover_adapter") as recover_adapter:
        await bluetooth_auto_recovery.recover_adapter(0, "00:00:00:00:00:00")

    assert recover_adapter.called
    assert bluetooth_auto_recovery.recover_adapter is recover_adapter
    bluetooth_auto_recovery.recover_adapter = recover.recover_adapter


@pytest.fixture
def cached_recover_module():
    """Put a mock recover module in the cache, restoring the cache afterwards."""
    key = f"{bluetooth_auto_recovery.__name__}.recover"
    mock_module = MagicMock()
    prev = bluetooth_auto_recovery._MODULE_CACHE.get(key)
    bluetooth_auto_recovery._MODULE_CACHE[key] = mock_module
    yield mock_module
    if prev is None:
        bluetooth_auto_recovery._MODULE_CACHE.pop(key, None)
    else:
        bluetooth_auto_recovery._MODULE_CACHE[key] = prev


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wrapper", "name", "expected"),
    [
        (_RECOVER_ADAPTER_WRAPPER, "recover_adapter", True),
        (
            _RECOVER_ADAPTER_WITH_RESULT_WRAPPER,
            "recover_adapter_with_result",
            bluetooth_auto_recovery.AdapterRecoveryResult(True, "hci1"),
        ),
    ],
)
async def test_wrapper_uses_cached_module(
    cached_recover_module, wrapper, name, expected
):
    """A cached recover module is reused without re-importing."""
    mock_function = AsyncMock(return_value=expected)
    setattr(cached_recover_module, name, mock_function)

    assert await wrapper(1, "AA:BB:CC:DD:EE:FF", True) is expected
    mock_function.assert_awaited_once_with(1, "AA:BB:CC:DD:EE:FF", True)
