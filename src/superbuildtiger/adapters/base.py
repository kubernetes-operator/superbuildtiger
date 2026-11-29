from abc import ABC, abstractmethod

class PlanningAdapter(ABC):
    """Only produces metadata. Runtime lifecycle adapters are *not* implemented."""
    name = "base"
    priority = 99
    @abstractmethod
    def describe(self, spec: dict) -> dict:
        raise NotImplementedError

    def install(self, *args, **kwargs):
        raise RuntimeError("Live installation not implemented and disabled by design")
    def upgrade(self, *args, **kwargs):
        raise RuntimeError("Live upgrade not implemented and disabled by design")
