from .base import PlanningAdapter

class KubeadmPlanner(PlanningAdapter):
    name = "kubeadm"
    priority = 2
    def describe(self, spec):
        return {
            "engine": self.name,
            "priority": self.priority,
            "future_outputs": ["kubeadm cluster config", "node OS preparation", "join and lifecycle runbooks"],
            "runtime_implemented": False,
            "dependency_sources": ["kubeadm/kubelet binaries", "OS repo", "selected CNI", "selected Add-ons"],
            "note": "Phase 2 only; no kubeadm execution; separate lifecycle from Kubespray"
        }
