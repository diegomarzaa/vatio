"""Hardware and OS power-management providers (orchestrate existing Linux daemons)."""

from vatio.providers.base import Provider, ProviderStatus
from vatio.providers.charge_limit import ChargeLimitProvider
from vatio.providers.conflicts import ConflictDetector
from vatio.providers.containers import ContainerProvider
from vatio.providers.dgpu import DGPUProvider
from vatio.providers.display import DisplayProvider
from vatio.providers.power_profiles import PowerProfilesProvider
from vatio.providers.radios import RadiosProvider
from vatio.providers.systemd_apps import SystemdAppProvider

__all__ = [
    "ChargeLimitProvider",
    "ConflictDetector",
    "ContainerProvider",
    "DGPUProvider",
    "DisplayProvider",
    "PowerProfilesProvider",
    "Provider",
    "ProviderStatus",
    "RadiosProvider",
    "SystemdAppProvider",
]
