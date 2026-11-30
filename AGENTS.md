# Instructions for Codex and Claude Code

Read `README.md`, `docs/01-product-requirements.md`, `docs/02-system-architecture.md`, `docs/06-security-and-safety.md`, `docs/07-acceptance-tests.md` before editing implementation.

**Invariants**
1. Do not perform SSH, `ansible-playbook`, `kubectl apply/delete`, `helm install/upgrade`, `kubeadm`, `clusterctl`, OS modifications, firewall changes, or live downloads unless explicitly building the future reviewed Runner within an isolated test fixture and the task authorizes it. The server and dev tooling may *generate* installer bundles whose `install.sh` performs these steps, but only the operator runs them at the site (ADR 0006); offline assets and OS repositories come from the Builder (`superbuildtiger builder` / `serve --builder`), which runs only on an internet-connected build host (ADR 0007).
2. `Installer 생성` must be visible after Step 12 is confirmed. Separate draft **plan output** from verified offline **installable bundle**; do not label placeholder files installable. A bundle is `installable` only when every readiness blocker passes and (air-gap) every asset matches its SHA-256 (ADR 0006).
3. Kubespray is priority 1, kubeadm priority 2, Cluster API (CMP) priority 3. Keep engine-specific upgrade/patch/scale/recovery procedures independent.
4. Bastion is a shared Customer/Site management resource. Never assume one Bastion per cluster or require NIC/VLAN configuration for Bastion. Never put Bastion on workload data path. The optional Bastion NFS for *validation* is tagged as non-production.
5. Model multiple cluster NIC attachments with independent: network purpose, physical interfaces/bond, VLAN mode/ID, IP/CIDR, MTU, switch/port and routing. No slash-separated compound input field.
6. Customer and business hierarchy is Customer > Project > Site > Service > Cluster, all identifiers stable.
7. Do not hard-code upstream OS support or component combinations in UI; use *release-pinned* capability catalog and Playce verification flags.
8. All actions that can modify production require explicit target/context, immutable manifest, backups/rollback or recovery plan, approval, and revalidation. Unknown upgrades are blocked until read-only discovery and engine confirmation.
9. Tests must be meaningful and non-destructive. Do not invent performance benchmark results or asset sizes.
10. Never commit plaintext SSH keys, kubeconfigs, passwords, tokens, cert private keys, or customer secrets. Treat stored infrastructure information as confidential.

**First coding task**: `docs/12-dev-sprint-01.md` (Codex instructions: `docs/prompts/CODEX_START.md`; Claude instructions: `docs/prompts/CLAUDE_START.md`). Keep the UX mockup runnable without internet and do not silently remove previously agreed features.
