"""Boot-time schema upgrades for fixed (non per-cluster) tables.

These helpers used to run on every repository call. In PostgreSQL even a no-op
``ALTER TABLE ... ADD COLUMN IF NOT EXISTS`` / ``ALTER COLUMN ... TYPE`` takes an
ACCESS EXCLUSIVE lock, so running them per request serialized reads behind any
open transaction and showed up as DDL in every traced transaction.

They now run once per process start from ``init_database`` (under the advisory
lock, before the app accepts requests). Per-cluster inventory tables are not
handled here: their helpers inspect columns first and only ALTER when missing,
on the collection path.

Adding a new column/table upgrade: add it to the relevant ``ensure_*`` helper
(and to schema.postgres.sql for fresh installs). Do not call ``ensure_*`` from
request paths.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def apply_schema_migrations(connection) -> None:
    from backend.app.db.agentruntime import ensure_agentruntime_is_prod_column
    from backend.app.db.jobs_scheduled import ensure_jobs_scheduled_table
    from backend.app.db.k8s_inventory import (
        ensure_infra_cluster_display_name_column,
        ensure_vsphere_infra_info_table,
    )
    from backend.app.db.mailserver_config import ensure_mailserver_config_table
    from backend.app.db.mynotes import ensure_mynote_name_column_width
    from backend.app.db.prompt_offer import ensure_prompt_offer_table
    from backend.app.db.received_mail import ensure_received_mail_table
    from backend.app.db.users import ensure_users_prod_columns
    from backend.app.db.workflow import ensure_workflow_tables
    from backend.app.db.workflow_template import ensure_workflow_template_table

    # users first: other tables reference users.idx and seeding reads users.
    ensure_users_prod_columns(connection)
    ensure_agentruntime_is_prod_column(connection)
    ensure_infra_cluster_display_name_column(connection)
    ensure_vsphere_infra_info_table(connection)
    ensure_jobs_scheduled_table(connection)
    ensure_received_mail_table(connection)
    ensure_prompt_offer_table(connection)
    ensure_mailserver_config_table(connection)
    ensure_mynote_name_column_width(connection)
    ensure_workflow_tables(connection)
    ensure_workflow_template_table(connection)
    logger.info("Schema migrations applied (boot-time)")
