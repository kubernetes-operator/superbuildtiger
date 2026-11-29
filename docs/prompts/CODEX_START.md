# Codex: First Implementation Sprint

Working directory is `/ai/superbuildtiger`.

1. Read `AGENTS.md`, `START_HERE_KO.md` and `docs/12-dev-sprint-01.md` in full.
2. Read `docs/01-product-requirements.md`, `docs/02-system-architecture.md`, `docs/03-data-model.md`, `docs/06-security-and-safety.md`, `docs/11-api-contract.md` and existing Python code/tests.
3. Implement Sprint 01 described in `docs/12-dev-sprint-01.md` **in order** (not just a plan). Start with normalized data model and local API, then the wizard integration and tests.
4. Preserve existing v0.8 mockup UX, especially Step 12 → Installer 생성, multi-cluster/customer switch, shared Bastion, NIC/VLAN, five cluster-centered diagrams, and simulated Runner. Make incremental changes, avoid a total redesign.
5. The sprint is LOCAL DEVELOPMENT ONLY: Do not SSH into customer nodes, run Ansible/Helm/kubectl deployment, download OS/images, change OS settings, or implement live upgrade.
6. Build Plan is metadata-only and must remain clearly NON-INSTALLABLE until all required assets and digests are fetched, verified and packaged in a later milestone.
7. Run all tests; update the API contract and README when implementation changes; report actual test outcomes and remaining gaps.

Final response should state changed files, commands/tests, how to launch the UI locally, pending decisions and a concise next step.
