# 10. Cluster-first architecture diagram requirements

## Outputs (five customer diagrams)

1. **Big Picture**: show overall service topology for every selected cluster; draw external client → Edge/L4 → Gateway API controller/data plane → Service → Pod; Control Plane and Worker groups separate; Bastion in small dashed management block only.
2. **Hardware**: per physical/virtual server, CPU/RAM/disk/node role; switch-to-server NIC, local vs SAN/NAS dependency; cluster boundaries and actual fault domains; Bastion shown as separate management utility server and not diagram center.
3. **Network**: customer-provided Routers/Firewalls/L4/Switches, links with source switch-port/target interface/bond/VLAN and subnet; multiple networks (`management`, `API`, `external`, `internal`, `data`, `backup` and custom). Kubernetes overlay network and Pod/Service CIDR visually separate from physical links. Do not infer fabricated cable/link connectivity from a mere same-subnet label.
4. **Software**: server-based inventory: each Control Plane, Worker, Network Node, Infra Node shows OS, runtime, kubelet, CNI/CSI and relevant add-ons. Distinguish static pods, DaemonSets and scheduled deployments. Bastion tools only `installer`, `upgrade`, `kubectl`, optional *labeled validation NFS*.
5. **Interface**: label control-plane API and etcd/kubelet network, NodePort/L4/HTTPRoute/Gateway API external service path, Pod/service data flows and permitted management/upgrade paths. Gateway API control-plane config is not mistaken for user traffic hop through kube-apiserver. Bastion not service data path.

## Render rules

- Color neutral (monochrome Draw.io-like), sparse status labels and distinct line styles.
- Solid = runtime data path, dotted/dashed = management/installer paths; monitoring/telemetry separately labeled.
- Only show details explicitly entered or observed; otherwise `미정/계획`, never invented hardware ports, latencies, link capacity or traffic.
- Every diagram must be exportable to vector SVG (future draw.io XML optional) and include spec revision/date and selected cluster/complete-project scope.
- Per-cluster variants plus multi-cluster Big Picture, with clickable nodes showing a detail inspector.
