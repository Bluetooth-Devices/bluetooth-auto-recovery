from __future__ import annotations

__version__ = "1.6.4"

import asyncio
import importlib
import sys
from typing import TYPE_CHECKING

from .models import AdapterRecoveryResult

if TYPE_CHECKING:
    from types import ModuleType

_MODULE_CACHE: dict[str, ModuleType] = {}


async def _async_get_recover_module() -> ModuleType:
    """Late import the `bluetooth_auto_recovery.recover` module.

    Once imported, the package-level wrappers are replaced with the
    module's own functions so later calls skip this lookup.
    """
    recover_module_name = f"{__package__}.recover"

    if not (recover_module := _MODULE_CACHE.get(recover_module_name)):
        loop = asyncio.get_running_loop()
        recover_module = await loop.run_in_executor(
            None, importlib.import_module, recover_module_name
        )
        _MODULE_CACHE[recover_module_name] = recover_module
        this_module = sys.modules[__package__]
        this_module.recover_adapter = recover_module.recover_adapter  # type: ignore[attr-defined]
        this_module.recover_adapter_with_result = (  # type: ignore[attr-defined]
            recover_module.recover_adapter_with_result
        )

    return recover_module


async def recover_adapter(hci: int, mac: str, gone_silent: bool = False) -> bool:
    """Recover the Bluetooth adapter with the given HCI and MAC address.

    This function is a wrapper that late imports
    the `bluetooth_auto_recovery.recover` module and calls
    its `recover_adapter` function.
    """
    recover_module = await _async_get_recover_module()
    return await recover_module.recover_adapter(hci, mac, gone_silent)


async def recover_adapter_with_result(
    hci: int, mac: str, gone_silent: bool = False
) -> AdapterRecoveryResult:
    """Recover the adapter and report the name it ended up under.

    Like `recover_adapter`, but the result also carries the adapter's
    current name, which changes when a reset moves it (e.g. hci0 -> hci1).
    """
    recover_module = await _async_get_recover_module()
    return await recover_module.recover_adapter_with_result(hci, mac, gone_silent)


__all__ = ["AdapterRecoveryResult", "recover_adapter", "recover_adapter_with_result"]
