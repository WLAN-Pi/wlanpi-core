import importlib.util
import itertools
from pathlib import Path

import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from wlanpi_core.core.models import Base

VERSIONS = (
    Path(__file__).resolve().parent.parent / "wlanpi_core" / "alembic" / "versions"
)
BASELINE = VERSIONS / "6b98c9fd8477_initial_migration.py"
OAUTH_TABLES = {
    "oauth_clients",
    "oauth_pending_requests",
    "oauth_authorization_codes",
    "oauth_grants",
    "oauth_refresh_tokens",
    "oauth_access_tokens",
}


def _load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _revisions_base_to_head():
    """Load every revision module, oldest first, following down_revision."""
    script = ScriptDirectory(str(VERSIONS.parent))
    (head,) = script.get_heads()
    chain = list(script.walk_revisions("base", head))
    return [_load(Path(rev.path)) for rev in reversed(chain)]


def test_revisions_form_one_chain_from_the_baseline():
    revisions = _revisions_base_to_head()

    assert revisions[0].revision == "6b98c9fd8477"
    assert revisions[0].down_revision is None
    for older, newer in itertools.pairwise(revisions):
        assert newer.down_revision == older.revision


def test_baseline_creates_only_the_pre_oauth_tables():
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                _load(BASELINE).upgrade()
            assert set(sa.inspect(conn).get_table_names()) == (
                set(Base.metadata.tables) - OAUTH_TABLES
            )
    finally:
        engine.dispose()


def test_upgrade_to_head_creates_model_schema_and_downgrade_drops_it():
    revisions = _revisions_base_to_head()
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                for revision in revisions:
                    revision.upgrade()
            assert sorted(sa.inspect(conn).get_table_names()) == sorted(
                Base.metadata.tables
            )
            assert compare_metadata(ctx, Base.metadata) == []

            with Operations.context(ctx):
                for revision in reversed(revisions):
                    revision.downgrade()
            assert sa.inspect(conn).get_table_names() == []
    finally:
        engine.dispose()


def test_oauth_revision_skips_tables_that_create_all_already_made():
    """A device that ran the OAuth stack before CORE-0a has the tables live.

    Its database has no alembic_version, so startup stamps the baseline and
    then runs this revision against existing tables: the upgrade must be a
    no-op that keeps the rows, and re-running it must not fail.
    """
    oauth_revision = _revisions_base_to_head()[-1]
    engine = sa.create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO oauth_clients (client_id, redirect_uris, dynamic) "
                    "VALUES ('pre-registered', '[]', 0)"
                )
            )

        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                oauth_revision.upgrade()
            rows = (
                conn.execute(sa.text("SELECT client_id FROM oauth_clients"))
                .scalars()
                .all()
            )
        assert rows == ["pre-registered"]

        with engine.connect() as conn:
            assert (
                compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
            )

        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                oauth_revision.upgrade()
                oauth_revision.downgrade()
    finally:
        engine.dispose()
