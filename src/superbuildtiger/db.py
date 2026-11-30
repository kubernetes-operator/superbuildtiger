"""SQLite storage and versioned migrations for Sprint 01 (planning data only).

Stores customer/business hierarchy, shared Bastion references, network segments,
draft revisions, build-plan jobs and audit events. It must never hold credentials,
kubeconfigs, SSH keys, tokens or certificate private keys (see `secrets_guard`).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "sprint01-initial", """
CREATE TABLE customers (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, code)
);
-- Server-side authorization: which principal may act on which customer.
CREATE TABLE principal_grants (
    principal_id TEXT NOT NULL,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    role TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (principal_id, customer_id)
);
CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    code TEXT,
    name TEXT NOT NULL,
    build_year INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE (customer_id, code)
);
CREATE TABLE sites (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    name TEXT NOT NULL,
    zone TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (customer_id, name)
);
CREATE TABLE services (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    customer_id TEXT NOT NULL REFERENCES customers(id),
    name TEXT NOT NULL,
    env TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (project_id, name)
);
-- Bastion is a shared Customer/Site management resource. No NIC/VLAN columns by design.
CREATE TABLE bastions (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    site_id TEXT NOT NULL REFERENCES sites(id),
    name TEXT NOT NULL,
    host_fqdn TEXT,
    purpose TEXT NOT NULL DEFAULT 'install-upgrade-kubectl',
    nfs_validation INTEGER NOT NULL DEFAULT 0,
    nfs_export TEXT NOT NULL DEFAULT '/playcecloud/data/nfsshare',
    external_ref TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (customer_id, external_ref)
);
CREATE TABLE clusters (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    service_id TEXT NOT NULL REFERENCES services(id),
    site_id TEXT NOT NULL REFERENCES sites(id),
    bastion_id TEXT REFERENCES bastions(id),
    name TEXT NOT NULL,
    context TEXT,
    engine TEXT NOT NULL,
    applied_revision INTEGER,
    observed_snapshot_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (service_id, name)
);
CREATE TABLE draft_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_id TEXT NOT NULL REFERENCES clusters(id),
    revision INTEGER NOT NULL,
    design_json TEXT NOT NULL,
    design_sha256 TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    wizard_step INTEGER,
    source TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (cluster_id, revision)
);
CREATE TABLE network_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_revision_id INTEGER NOT NULL REFERENCES draft_revisions(id),
    cluster_id TEXT NOT NULL REFERENCES clusters(id),
    segment_key TEXT NOT NULL,
    purpose TEXT,
    name TEXT,
    vlan_mode TEXT NOT NULL,
    vlan_id INTEGER,
    subnet TEXT,
    gateway TEXT,
    mtu INTEGER,
    switch TEXT,
    routing TEXT,
    position INTEGER NOT NULL,
    UNIQUE (draft_revision_id, segment_key)
);
CREATE TABLE network_attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id INTEGER NOT NULL REFERENCES network_segments(id),
    node_id TEXT NOT NULL,
    interface TEXT,
    bond TEXT,
    vlan_interface TEXT,
    ip_cidr TEXT,
    mtu INTEGER,
    switch TEXT,
    port TEXT,
    position INTEGER NOT NULL
);
CREATE TABLE build_plan_jobs (
    id TEXT PRIMARY KEY,
    cluster_id TEXT NOT NULL REFERENCES clusters(id),
    customer_id TEXT NOT NULL REFERENCES customers(id),
    spec_revision INTEGER NOT NULL,
    operation TEXT NOT NULL,
    bundle_mode TEXT NOT NULL,
    state TEXT NOT NULL,
    package_kind TEXT NOT NULL,
    bundle_installable INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    history_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (bundle_installable = 0),
    CHECK (state IN ('DRAFT','VALIDATING','BLOCKED','PLAN_ONLY_NOT_READY_FOR_INSTALL','FAILED'))
);
CREATE TABLE audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    customer_id TEXT,
    action TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT,
    outcome TEXT NOT NULL,
    detail_json TEXT
);
CREATE INDEX idx_audit_customer ON audit_events(customer_id, at);
CREATE INDEX idx_draft_cluster ON draft_revisions(cluster_id, revision);
"""),
    (2, "sprint01b-workspace-ui-state", """
ALTER TABLE draft_revisions ADD COLUMN ui_state_json TEXT;
ALTER TABLE draft_revisions ADD COLUMN source_document_json TEXT;
CREATE INDEX idx_grants_customer ON principal_grants(customer_id)
"""),
    (3, "sprint02-installable-bundles", """
CREATE TABLE installer_bundles (
    id TEXT PRIMARY KEY,
    cluster_id TEXT NOT NULL REFERENCES clusters(id),
    customer_id TEXT NOT NULL REFERENCES customers(id),
    spec_revision INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('airgap', 'online')),
    engine TEXT NOT NULL,
    engine_release TEXT NOT NULL,
    kubernetes_version TEXT,
    state TEXT NOT NULL CHECK (state IN ('READY', 'FAILED')),
    installable INTEGER NOT NULL DEFAULT 0 CHECK (installable IN (0, 1)),
    filename TEXT,
    size INTEGER,
    sha256 TEXT,
    manifest_json TEXT,
    readiness_json TEXT,
    error TEXT,
    unverified_release_accepted INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (installable = 0 OR (state = 'READY' AND sha256 IS NOT NULL))
);
CREATE INDEX idx_bundles_cluster ON installer_bundles(cluster_id, created_at)
"""),
]


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    for version, name, sql in MIGRATIONS:
        if version in applied:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
                conn.execute(stmt)
            conn.execute("INSERT INTO schema_migrations(version, name) VALUES (?, ?)", (version, name))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return max(v for v, _, _ in MIGRATIONS)
