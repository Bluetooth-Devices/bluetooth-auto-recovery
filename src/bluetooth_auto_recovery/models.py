from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AdapterRecoveryResult:
    """The outcome of recovering an adapter.

    ``hci_name`` is the name it was last found under, or None if never found.
    """

    recovered: bool
    hci_name: str | None
