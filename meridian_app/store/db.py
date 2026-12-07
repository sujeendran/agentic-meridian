"""SQLAlchemy 2.0 ORM tables and engine setup for the project store (app.db)."""
import weakref
from pathlib import Path

from sqlalchemy import JSON, Engine, ForeignKey, Index, UniqueConstraint, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, SessionTransactionOrigin, mapped_column

_WRITE = "meridian_write_txn"  # connection execution option: begin with BEGIN IMMEDIATE
_ENGINES: "weakref.WeakSet[Engine]" = weakref.WeakSet()  # engines made by make_engine


class Base(DeclarativeBase):
    pass


class ProjectRow(Base):
    __tablename__ = "projects"
    seq: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    client: Mapped[str] = mapped_column(default="")
    brand: Mapped[str] = mapped_column(default="")
    description: Mapped[str] = mapped_column(default="")
    created_at: Mapped[str]
    updated_at: Mapped[str]


class FileRow(Base):
    __tablename__ = "files"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    filename: Mapped[str]
    path: Mapped[str]
    sha256: Mapped[str]
    size: Mapped[int]
    uploaded_at: Mapped[str]
    # Where a file came from when the app made it (S7 public data: source, url, series,
    # fetched_at, terms, conversion); None for uploads. Nullable: the additive migration adds it.
    origin: Mapped[dict | None] = mapped_column(JSON, default=None, nullable=True)


class PackageRow(Base):
    __tablename__ = "packages"
    __table_args__ = (UniqueConstraint("project_id", "id"),)
    seq: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    id: Mapped[str]
    path: Mapped[str]
    meta: Mapped[dict] = mapped_column(JSON)


class ConfigRow(Base):
    __tablename__ = "configs"
    __table_args__ = (UniqueConstraint("project_id", "id"),)
    seq: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    id: Mapped[str]
    name: Mapped[str]
    parent_id: Mapped[str | None]
    package_id: Mapped[str]
    created_at: Mapped[str]
    created_by: Mapped[str]
    body: Mapped[dict] = mapped_column(JSON)
    stage0: Mapped[dict | None] = mapped_column(JSON, default=None)


class RunRow(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    config_id: Mapped[str]
    preset: Mapped[str]
    status: Mapped[str] = mapped_column(default="queued")
    job_id: Mapped[int | None]
    created_at: Mapped[str]
    started_at: Mapped[str | None]
    finished_at: Mapped[str | None]
    created_by: Mapped[str]
    artifacts_dir: Mapped[str] = mapped_column(default="")
    scorecard: Mapped[dict | None] = mapped_column(JSON, default=None)
    error: Mapped[str | None]


class JobRow(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_lane_status", "lane", "status"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str]
    lane: Mapped[str]
    status: Mapped[str] = mapped_column(default="queued")
    payload: Mapped[dict] = mapped_column(JSON)
    result: Mapped[dict | None] = mapped_column(JSON, default=None)
    error: Mapped[dict | None] = mapped_column(JSON, default=None)
    progress: Mapped[dict | None] = mapped_column(JSON, default=None)
    created_at: Mapped[str]
    started_at: Mapped[str | None]
    finished_at: Mapped[str | None]
    created_by: Mapped[str]
    run_id: Mapped[int | None]
    workdir: Mapped[str] = mapped_column(default="")


class OptimizationRow(Base):
    """A saved budget-optimization scenario; its status mirrors its `optimize` job."""
    __tablename__ = "optimizations"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    run_id: Mapped[int] = mapped_column(index=True)
    name: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(default="queued")
    job_id: Mapped[int | None]
    created_at: Mapped[str]
    created_by: Mapped[str]
    request: Mapped[dict] = mapped_column(JSON)
    result: Mapped[dict | None] = mapped_column(JSON, default=None)
    error: Mapped[str | None]


class BriefRow(Base):
    """A client brief version; the latest version is the current brief."""
    __tablename__ = "briefs"
    __table_args__ = (UniqueConstraint("project_id", "version"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    version: Mapped[int]
    status: Mapped[str] = mapped_column(default="draft")
    body: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str]
    created_by: Mapped[str]
    approved_at: Mapped[str | None]
    approved_by: Mapped[str | None]


class ExpectationRow(Base):
    __tablename__ = "expectations"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    active: Mapped[bool] = mapped_column(default=True)
    body: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str]
    created_by: Mapped[str]
    updated_at: Mapped[str]


class ReferenceRow(Base):
    """A reference model: headline numbers from a model built outside the app (core/reference.py)."""
    __tablename__ = "reference_models"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(default="")
    layout: Mapped[str] = mapped_column(default="")
    body: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str]
    created_by: Mapped[str]
    updated_at: Mapped[str]


class ProjectSettingsRow(Base):
    """Small per-project settings: taxonomy overrides, defaults_seeded."""
    __tablename__ = "project_settings"
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)
    updated_at: Mapped[str]


class PriorProposalRow(Base):
    __tablename__ = "prior_proposals"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    config_id: Mapped[str]
    source: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending")
    job_id: Mapped[int | None]
    items: Mapped[list] = mapped_column(JSON, default=list)
    candidate_config_id: Mapped[str | None]
    approved_config_id: Mapped[str | None]
    summary: Mapped[str] = mapped_column(default="")
    notes: Mapped[list] = mapped_column(JSON, default=list)
    instructions: Mapped[str] = mapped_column(default="")
    brief_version: Mapped[int | None]
    error: Mapped[str | None]
    created_at: Mapped[str]
    created_by: Mapped[str]


class PackageStatusRow(Base):
    """Review status of a data package (S4). A package without a row counts as approved."""
    __tablename__ = "package_status"
    __table_args__ = (UniqueConstraint("project_id", "package_id"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    package_id: Mapped[str]
    status: Mapped[str] = mapped_column(default="approved")  # draft | approved | rejected
    source: Mapped[str] = mapped_column(default="")  # recipe | import | agent | edit
    job_id: Mapped[int | None]
    spec_id: Mapped[int | None]
    reproducible: Mapped[bool | None]
    note: Mapped[str] = mapped_column(default="")
    created_at: Mapped[str]
    created_by: Mapped[str]
    decided_at: Mapped[str | None]
    decided_by: Mapped[str | None]


class ImportSpecRow(Base):
    """A saved ImportSpec version (edits create a new row with parent_id)."""
    __tablename__ = "import_specs"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    parent_id: Mapped[int | None]
    body: Mapped[dict] = mapped_column(JSON)
    note: Mapped[str] = mapped_column(default="")
    created_at: Mapped[str]
    created_by: Mapped[str]


class ConfigApprovalRow(Base):
    """Who approved a config's priors, how, and against what brief/expectations."""
    __tablename__ = "config_approvals"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    config_id: Mapped[str] = mapped_column(index=True)
    actor: Mapped[str]
    via: Mapped[str]
    proposal_id: Mapped[int | None]
    base_config_id: Mapped[str | None]
    brief_version: Mapped[int | None]
    expectations: Mapped[list] = mapped_column(JSON, default=list)
    note: Mapped[str] = mapped_column(default="")
    at: Mapped[str]


class EventRow(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    ts: Mapped[str]
    actor: Mapped[str]
    type: Mapped[str]
    data: Mapped[dict] = mapped_column(JSON)


@event.listens_for(Session, "after_transaction_create")
def _write_session_begins_immediate(session: Session, transaction):
    """An explicit `with s.begin():` on one of our engines is a write transaction:
    connect now with the write option, so it starts with BEGIN IMMEDIATE (takes
    the write lock up front: no SQLITE_BUSY on lock upgrade). Autobegun
    read-only sessions get a plain deferred BEGIN and never wait on writers."""
    if transaction.parent is not None or transaction.origin is not SessionTransactionOrigin.BEGIN:
        return
    bind = session.bind
    if isinstance(bind, Engine) and bind in _ENGINES:
        session.connection(execution_options={_WRITE: True})


def make_engine(db_path: Path) -> Engine:
    """SQLite engine in WAL mode; write sessions (`s.begin()`) take the lock up
    front with BEGIN IMMEDIATE, reads use a deferred BEGIN (WAL readers never
    block behind a writer)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False,
                                                                 "timeout": 30})

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _):
        dbapi_conn.isolation_level = None  # we emit BEGIN ourselves
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn):
        write = conn.get_execution_options().get(_WRITE, False)
        conn.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")

    _ENGINES.add(engine)
    with engine.connect() as conn:
        conn = conn.execution_options(**{_WRITE: True})
        with conn.begin():
            Base.metadata.create_all(conn)
            _add_missing_columns(conn)
    return engine


def _add_missing_columns(conn) -> list[str]:
    """Additive migration: create_all makes missing tables but never alters existing ones,
    so add model columns an older database lacks. A new column on an existing table must
    be nullable or carry a server_default (SQLite's ADD COLUMN rule)."""
    from sqlalchemy import inspect
    insp = inspect(conn)
    added = []
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(dialect=conn.dialect)}'
            if col.server_default is not None:
                ddl += " DEFAULT '" + str(col.server_default.arg).replace("'", "''") + "'"
            elif not col.nullable:
                raise RuntimeError(f"new column {table.name}.{col.name} needs a server_default or nullable")
            conn.exec_driver_sql(ddl)
            added.append(f"{table.name}.{col.name}")
    return added


class ExperimentRow(Base):
    """An experiment (S5): a base config, a fit budget and scenarios run by the engine."""
    __tablename__ = "experiments"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str]
    goal: Mapped[str] = mapped_column(default="")
    base_config_id: Mapped[str]
    max_fits: Mapped[int]
    confirm_reserve: Mapped[int]
    screen_preset: Mapped[str] = mapped_column(default="quick")
    confirm_preset: Mapped[str] = mapped_column(default="full")
    autopilot: Mapped[bool] = mapped_column(default=True)
    prior_freedom: Mapped[str] = mapped_column(default="envelope", server_default="envelope")
    lock_media: Mapped[bool] = mapped_column(default=False, server_default="0")
    status: Mapped[str] = mapped_column(default="running")
    needs_review: Mapped[bool] = mapped_column(default=False)
    review_job_id: Mapped[int | None]
    summary: Mapped[str] = mapped_column(default="")
    shortlist: Mapped[list] = mapped_column(JSON, default=list)
    question: Mapped[str] = mapped_column(default="")
    promoted_run_id: Mapped[int | None]
    promoted_at: Mapped[str | None]
    created_at: Mapped[str]
    created_by: Mapped[str]
    updated_at: Mapped[str]
    finished_at: Mapped[str | None]


class ExperimentScenarioRow(Base):
    """One scenario of an experiment: a hypothesis, config changes, and its stages' results."""
    __tablename__ = "experiment_scenarios"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    experiment_id: Mapped[int] = mapped_column(ForeignKey("experiments.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    batch: Mapped[int]
    name: Mapped[str]
    hypothesis: Mapped[str] = mapped_column(default="")
    changes: Mapped[dict] = mapped_column(JSON)
    created_by: Mapped[str]
    config_id: Mapped[str | None]
    status: Mapped[str] = mapped_column(default="queued")
    reason: Mapped[str] = mapped_column(default="")
    notes: Mapped[list] = mapped_column(JSON, default=list)
    stage0_job_id: Mapped[int | None]
    screen_run_id: Mapped[int | None]
    confirm_run_id: Mapped[int | None]
    screen_score: Mapped[dict | None] = mapped_column(JSON)
    confirm_score: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[str]
    updated_at: Mapped[str]
