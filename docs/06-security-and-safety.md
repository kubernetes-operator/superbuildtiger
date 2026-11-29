# 06. Safety and security constraints

## 1. Irreversible or risky operations require gates

- Code generation does not perform privileged operations by default.
- Before a future `install/upgrade`: selected customer/project/site/cluster, engine, runtime context and **target hosts** confirmed; approval identifier and backed-up recoverable state recorded; manifest complete and verified.
- `--dry-run` is the default for all future mutating operations until explicit opt-in and approvals are designed. Cannot use `--force` to bypass unknown compatibility.
- Reruns must be idempotent, per-stage resumable, and must preserve receipts of applied OS changes.
- CP1-as-Runner must detect risk of updating self (loss of network, kubelet, etcd); warn and require restricted explicit confirmation.

## 2. Threat and data protections

- Customer/site isolation for metadata and share links; server-enforced RBAC and audit logs, not UI-only filtering.
- Bastion shared within authorized Customer/Site; cross-customer sharing off by default and requires distinct credential domains and approval.
- Never store kubeconfigs, passwords, tokens, private keys or SSH credentials in browser localStorage, GitHub or exported spec files.
- Encrypt sensitive store; log scrubbing on collected `kubectl` output, network IPs and hostnames where necessary.
- Discovery package must only use read operations and require customer approval before export; record what resources it collects and redact private annotations/environments.
- No automatic deletion of validation PVC/Namespace; benchmark Jobs stop load after scope completes; keep residual resources listed until manual cleanup.
- Network/Firewall changes need planned before/after details; do not disable SELinux, AppArmor or firewalld as a generic 'fix'.

## 3. What the current prototype actually does

The CLI only reads a local JSON file, checks deterministic schema rules and writes JSON/text metadata. It has **no SSH or cluster access**. `install` is intentionally refused. `Installer 생성` in HTML simulates a build; it does not fetch assets or produce an executable.
