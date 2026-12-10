from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AdapterRecoveryResult:
    """The outcome of recovering an adapter.

    ``hci_name`` is the name the adapter was last found under, which differs
    from the requested one when the adapter moved (e.g. ``hci0`` -> ``hci1``).
    It is ``None`` when the adapter was never found.
    """

    recovered: bool
    hci_name: str | None
