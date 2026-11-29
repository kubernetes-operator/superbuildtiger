from .base import PlanningAdapter

class KubesprayPlanner(PlanningAdapter):
    name = "kubespray"
    priority = 1
    def describe(self, spec):
        return {
            "engine": self.name,
            "priority": self.priority,
            "future_outputs": ["inventory/hosts.yaml", "inventory/group_vars", "ansible invocation plan"],
            "runtime_implemented": False,
            "dependency_sources": ["pinned kubespray release", "Kubespray offline generate_list", "selected OS repository", "selected CNI", "Helm add-on charts and images"],
            "note": "Adapter skeleton: no inventory, OS packages, OCI data or actual installer produced"
        }
