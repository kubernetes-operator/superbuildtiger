from .base import PlanningAdapter

class ClusterAPIPlanner(PlanningAdapter):
    name = "capi"
    priority = 3
    def describe(self, spec):
        return {
            "engine": self.name,
            "priority": self.priority,
            "future_outputs": ["CMP integration contract", "management-cluster and provider inventory", "Cluster/Machine templates"],
            "runtime_implemented": False,
            "dependency_sources": ["CAPI version", "selected provider images", "bootstrap and control plane provider", "OS image", "selected Add-ons"],
            "note": "CMP/Provider-dependent phase 3 only; no CAPI installation or lifecycle"
        }
