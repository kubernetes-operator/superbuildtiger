"""Engine-specific PLANNING adapters only. No cluster execution in this package."""
from .kubespray import KubesprayPlanner
from .kubeadm import KubeadmPlanner
from .capi import ClusterAPIPlanner

ADAPTERS = {
    "kubespray": KubesprayPlanner(),
    "kubeadm": KubeadmPlanner(),
    "capi": ClusterAPIPlanner(),
}
