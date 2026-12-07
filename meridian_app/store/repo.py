"""SQLite-backed project store (app.db) plus the per-project file layout.

Sync API, safe to call from any thread (one engine, short sessions; SQLite in
WAL mode). Records are returned as the pydantic views in store.models.
Lookups of unknown ids raise KeyError. Timestamps are ISO-8601 UTC strings.

File layout under settings.projects_dir():
    <project_id>/files/<file_id>_<filename>       uploaded raw files
    <project_id>/packages/<package_id>/            DataPackage folders
    <project_id>/runs/<run_id>/                    model.binpb, config.json, scorecard.json,
                                                   timeseries.json, curves/<window>.json
    <project_id>/jobs/<job_id>/                    job workdir: job.json, worker.log

Owner: store agent (implements every method).
"""
import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from meridian_app.core import datapkg
from meridian_app.core.config import ModelConfig, config_id
from meridian_app.core.datapkg import DataPackage, PackageMeta
from meridian_app.store import db
from meridian_app.core.business import ClientBrief, Expectation
from meridian_app.store.models import (Actor, ApprovalOut, BriefOut, ConfigOut, EventOut,
                                       ExperimentOut, ExpectationOut, FileOut, JobOut, OptimizationOut,
                                       ScenarioOut,
                                       ImportSpecOut, PackageStatusOut, PriorProposalOut,
                                       ProjectOut, ReferenceOut, RunOut)

_PROJECT_FIELDS = {"name", "client", "brand", "description"}
_RUN_FIELDS = {"status", "job_id", "started_at", "finished_at", "scorecard", "error"}
_JOB_FIELDS = {"status", "result", "error", "progress", "started_at", "finished_at", "run_id"}
_OPTIMIZATION_FIELDS = {"name", "status", "job_id", "result", "error"}
_PROPOSAL_FIELDS = {"status", "job_id", "items", "candidate_config_id", "approved_config_id",
                    "summary", "notes", "error"}
_EXPERIMENT_FIELDS = {"name", "goal", "max_fits", "confirm_reserve", "autopilot", "status", "needs_review",
                      "review_job_id", "summary", "shortlist", "question", "promoted_run_id",
                      "promoted_at", "finished_at"}
_SCENARIO_FIELDS = {"config_id", "status", "reason", "notes", "stage0_job_id", "screen_run_id",
                    "confirm_run_id", "screen_score", "confirm_score"}
_ACTIVE = ("queued", "running")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _out(model, row, **extra):
    data = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    return model(**data, **extra)


def _set_fields(row, fields: dict, allowed: set[str], what: str) -> None:
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update {what} fields: {sorted(bad)}")
    for k, v in fields.items():
        setattr(row, k, v)


_SAFE_NAME_BYTES = 120  # on-disk name cap (plus the "<id>_" prefix); filesystems allow 255 bytes


def _safe_name(filename: str) -> str:
    """Filesystem-safe name for an upload, at most _SAFE_NAME_BYTES bytes, extension kept.

    The original filename is kept in the DB; this is only the on-disk name.
    """
    safe = re.sub(r"[^\w.\- ]", "_", filename)
    if len(safe.encode()) <= _SAFE_NAME_BYTES:
        return safe
    stem, ext = Path(safe).stem, Path(safe).suffix
    if len(ext.encode()) > 16:  # not a real extension
        stem, ext = safe, ""
    room = _SAFE_NAME_BYTES - len(ext.encode())
    return stem.encode()[:room].decode(errors="ignore") + ext


class Store:
    _PATH_FIELDS = ("path", "artifacts_dir", "workdir")

    def __init__(self, db_path: Path, projects_dir: Path):
        self._projects_dir = Path(projects_dir)
        self._projects_dir.mkdir(parents=True, exist_ok=True)
        self._engine = db.make_engine(Path(db_path))

    def _localize(self, path: str) -> str:
        """Stored absolute paths point into the projects dir they were written under. If this
        store's projects dir is elsewhere (a copied or moved var dir), remap
        `.../projects/<prj_id>/rest` onto it, so a copy never reads or writes the original."""
        if not path:
            return path
        p = Path(path)
        if p.is_relative_to(self._projects_dir):
            return path
        parts = p.parts
        for i in range(len(parts) - 2, -1, -1):
            if parts[i] == "projects" and parts[i + 1].startswith("prj_"):
                return str(self._projects_dir.joinpath(*parts[i + 1:]))
        return path

    def _o(self, model, row, **extra):
        out = _out(model, row, **extra)
        fix = {f: self._localize(v) for f in self._PATH_FIELDS
               if isinstance(v := getattr(out, f, None), str) and self._localize(v) != v}
        return out.model_copy(update=fix) if fix else out

    def _session(self) -> Session:
        return Session(self._engine, expire_on_commit=False)

    def _get(self, s: Session, table, key, what: str, **where):
        row = s.get(table, key) if not where else s.scalars(
            select(table).filter_by(**where)).first()
        if row is None:
            raise KeyError(f"unknown {what} {key!r}")
        return row

    def _require_project(self, s: Session, project_id: str) -> db.ProjectRow:
        row = s.scalars(select(db.ProjectRow).filter_by(id=project_id)).first()
        if row is None:
            raise KeyError(f"unknown project {project_id!r}")
        return row

    # projects
    def create_project(self, name: str, client: str = "", brand: str = "",
                       description: str = "") -> ProjectOut:
        now = _now()
        pid = "prj_" + uuid.uuid4().hex[:8]
        with self._session() as s, s.begin():
            row = db.ProjectRow(id=pid, name=name, client=client, brand=brand,
                                description=description, created_at=now, updated_at=now)
            s.add(row)
        for sub in ("files", "packages", "runs", "jobs"):
            (self.project_dir(pid) / sub).mkdir(parents=True, exist_ok=True)
        return self._o(ProjectOut, row)

    def list_projects(self) -> list[ProjectOut]:
        with self._session() as s:
            rows = s.scalars(select(db.ProjectRow).order_by(db.ProjectRow.seq.desc()))
            return [self._o(ProjectOut, r) for r in rows]

    def get_project(self, project_id: str) -> ProjectOut:
        with self._session() as s:
            return self._o(ProjectOut, self._require_project(s, project_id))

    def update_project(self, project_id: str, **fields) -> ProjectOut:
        with self._session() as s, s.begin():
            row = self._require_project(s, project_id)
            _set_fields(row, fields, _PROJECT_FIELDS, "project")
            row.updated_at = _now()
        return self._o(ProjectOut, row)

    def project_dir(self, project_id: str) -> Path:
        return self._projects_dir / project_id

    # uploaded files
    def add_file(self, project_id: str, filename: str, content: bytes,
                 origin: dict | None = None) -> FileOut:
        """Save a project file. `origin` records where the app got it (e.g. a public data
        fetch); uploads have none."""
        filename = Path(filename).name or "file"
        safe = _safe_name(filename)
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = db.FileRow(project_id=project_id, filename=filename, path="",
                             sha256=hashlib.sha256(content).hexdigest(), size=len(content),
                             uploaded_at=_now(), origin=origin)
            s.add(row)
            s.flush()
            folder = self.project_dir(project_id) / "files"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{row.id}_{safe}"
            path.write_bytes(content)
            row.path = str(path)
        return self._o(FileOut, row)

    def list_files(self, project_id: str) -> list[FileOut]:
        with self._session() as s:
            self._require_project(s, project_id)
            rows = s.scalars(select(db.FileRow).filter_by(project_id=project_id)
                             .order_by(db.FileRow.id.desc()))
            return [self._o(FileOut, r) for r in rows]

    def get_file(self, project_id: str, file_id: int) -> FileOut:
        with self._session() as s:
            row = s.scalars(select(db.FileRow).filter_by(project_id=project_id,
                                                         id=file_id)).first()
            if row is None:
                raise KeyError(f"unknown file {file_id!r}")
            return self._o(FileOut, row)

    # data packages (folders written by core.datapkg.save_package under packages_dir)
    def packages_dir(self, project_id: str) -> Path:
        path = self.project_dir(project_id) / "packages"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def register_package(self, project_id: str, pkg: DataPackage) -> PackageMeta:
        meta = pkg.meta.model_copy(update={"project_id": project_id})
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = s.scalars(select(db.PackageRow).filter_by(project_id=project_id,
                                                            id=meta.id)).first()
            if row is None:
                s.add(db.PackageRow(project_id=project_id, id=meta.id, path=pkg.path,
                                    meta=meta.model_dump(mode="json")))
            else:
                row.path, row.meta = pkg.path, meta.model_dump(mode="json")
        return meta

    def _package_row(self, s: Session, project_id: str, package_id: str) -> db.PackageRow:
        row = s.scalars(select(db.PackageRow).filter_by(project_id=project_id,
                                                        id=package_id)).first()
        if row is None:
            raise KeyError(f"unknown package {package_id!r}")
        return row

    def list_packages(self, project_id: str) -> list[PackageMeta]:
        with self._session() as s:
            self._require_project(s, project_id)
            rows = s.scalars(select(db.PackageRow).filter_by(project_id=project_id)
                             .order_by(db.PackageRow.seq.desc()))
            return [PackageMeta(**r.meta) for r in rows]

    def get_package(self, project_id: str, package_id: str) -> DataPackage:
        with self._session() as s:
            row = self._package_row(s, project_id, package_id)
            path, meta = Path(self._localize(row.path)), row.meta
        try:
            return datapkg.load_package(path)
        except NotImplementedError:  # datapkg not available yet: read the JSON files directly
            return DataPackage(
                meta=PackageMeta(**json.loads((path / "package.json").read_text())),
                dictionary=[datapkg.VariableDef(**v)
                            for v in json.loads((path / "dictionary.json").read_text())],
                validation=datapkg.ValidationReport(
                    **json.loads((path / "validation.json").read_text())),
                path=str(path))

    # package review status (S4); no row = approved (packages made before S4)
    def set_package_status(self, project_id: str, package_id: str, *, status: str, actor: Actor,
                           source: str | None = None, job_id: int | None = None,
                           spec_id: int | None = None, reproducible: bool | None = None,
                           note: str | None = None, decided: bool = False) -> PackageStatusOut:
        with self._session() as s, s.begin():
            self._package_row(s, project_id, package_id)
            row = s.scalars(select(db.PackageStatusRow).filter_by(
                project_id=project_id, package_id=package_id)).first()
            if row is None:
                row = db.PackageStatusRow(project_id=project_id, package_id=package_id,
                                          created_at=_now(), created_by=actor)
                s.add(row)
            row.status = status
            for field, value in (("source", source), ("job_id", job_id), ("spec_id", spec_id),
                                 ("reproducible", reproducible), ("note", note)):
                if value is not None:
                    setattr(row, field, value)
            if decided:
                row.decided_at, row.decided_by = _now(), actor
            s.flush()
            return _out(PackageStatusOut, row)

    def package_status(self, project_id: str, package_id: str) -> PackageStatusOut:
        return self.package_statuses(project_id).get(package_id) or PackageStatusOut(package_id=package_id)

    def package_statuses(self, project_id: str) -> dict[str, PackageStatusOut]:
        with self._session() as s:
            rows = s.scalars(select(db.PackageStatusRow).filter_by(project_id=project_id))
            return {r.package_id: _out(PackageStatusOut, r) for r in rows}

    # import specs (S4)
    def add_import_spec(self, project_id: str, spec, *, actor: Actor, parent_id: int | None = None,
                        note: str = "") -> ImportSpecOut:
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = db.ImportSpecRow(project_id=project_id, parent_id=parent_id,
                                   body=spec.model_dump(mode="json"), note=note, created_at=_now(),
                                   created_by=actor)
            s.add(row)
            s.flush()
            return self._spec_out(row)

    @staticmethod
    def _spec_out(row) -> ImportSpecOut:
        return ImportSpecOut(id=row.id, project_id=row.project_id, parent_id=row.parent_id,
                             spec=row.body, note=row.note, created_at=row.created_at,
                             created_by=row.created_by)

    def get_import_spec(self, project_id: str, spec_id: int) -> ImportSpecOut:
        with self._session() as s:
            row = s.scalars(select(db.ImportSpecRow).filter_by(project_id=project_id, id=spec_id)).first()
            if row is None:
                raise KeyError(f"unknown import spec {spec_id!r}")
            return self._spec_out(row)

    def list_import_specs(self, project_id: str, limit: int = 50) -> list[ImportSpecOut]:
        with self._session() as s:
            rows = s.scalars(select(db.ImportSpecRow).filter_by(project_id=project_id)
                             .order_by(db.ImportSpecRow.id.desc()).limit(limit))
            return [self._spec_out(r) for r in rows]

    # model configs (id = core.config.config_id(body), the model's content hash)
    def add_config(self, project_id: str, body: ModelConfig, *, actor: Actor,
                   parent_id: str | None = None) -> ConfigOut:
        """Add a config; a body whose id already exists returns the existing row.

        The model is immutable, but its metadata is not: when the existing row's name,
        notes or prior rationale/source differ from `body` (none of which are part of
        the hash), they are updated on that row, so renames and notes persist. Its
        parent, creator, created_at and stage-0 report are kept.
        """
        cid = config_id(body)
        data = body.model_dump(mode="json")
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = s.scalars(select(db.ConfigRow).filter_by(project_id=project_id,
                                                           id=cid)).first()
            if row is None:
                row = db.ConfigRow(project_id=project_id, id=cid, name=body.name,
                                   parent_id=parent_id, package_id=body.package_id,
                                   created_at=_now(), created_by=actor, body=data)
                s.add(row)
            elif row.body != data:  # same hash: only metadata differs
                row.name, row.body = body.name, data
            return self._config_out(row, self._approval_for(s, project_id, cid))

    @staticmethod
    def _config_out(row: db.ConfigRow, approval: ApprovalOut | None = None) -> ConfigOut:
        data = {c.name: getattr(row, c.name) for c in row.__table__.columns if c.name != "seq"}
        return ConfigOut(**data, approval=approval)

    def _approval_for(self, s: Session, project_id: str, config_id: str) -> ApprovalOut | None:
        row = s.scalars(select(db.ConfigApprovalRow).filter_by(project_id=project_id, config_id=config_id)
                        .order_by(db.ConfigApprovalRow.id.desc()).limit(1)).first()
        return _out(ApprovalOut, row) if row else None

    def _approvals(self, s: Session, project_id: str) -> dict[str, ApprovalOut]:
        rows = s.scalars(select(db.ConfigApprovalRow).filter_by(project_id=project_id)
                         .order_by(db.ConfigApprovalRow.id))
        return {r.config_id: _out(ApprovalOut, r) for r in rows}  # later rows win

    def _config_row(self, s: Session, project_id: str, config_id: str) -> db.ConfigRow:
        row = s.scalars(select(db.ConfigRow).filter_by(project_id=project_id,
                                                       id=config_id)).first()
        if row is None:
            raise KeyError(f"unknown config {config_id!r}")
        return row

    def get_config(self, project_id: str, config_id: str) -> ConfigOut:
        with self._session() as s:
            return self._config_out(self._config_row(s, project_id, config_id),
                                    self._approval_for(s, project_id, config_id))

    def list_configs(self, project_id: str) -> list[ConfigOut]:
        with self._session() as s:
            self._require_project(s, project_id)
            approvals = self._approvals(s, project_id)
            rows = s.scalars(select(db.ConfigRow).filter_by(project_id=project_id)
                             .order_by(db.ConfigRow.seq.desc()))
            return [self._config_out(r, approvals.get(r.id)) for r in rows]

    def set_config_stage0(self, project_id: str, config_id: str, report: dict) -> ConfigOut:
        with self._session() as s, s.begin():
            row = self._config_row(s, project_id, config_id)
            row.stage0 = report
            return self._config_out(row, self._approval_for(s, project_id, config_id))

    def add_approval(self, project_id: str, config_id: str, *, actor: Actor, via: str,
                     proposal_id: int | None = None, base_config_id: str | None = None,
                     brief_version: int | None = None, expectations: list[dict] | None = None,
                     note: str = "") -> ApprovalOut:
        with self._session() as s, s.begin():
            self._config_row(s, project_id, config_id)
            row = db.ConfigApprovalRow(project_id=project_id, config_id=config_id, actor=actor, via=via,
                                       proposal_id=proposal_id, base_config_id=base_config_id,
                                       brief_version=brief_version, expectations=expectations or [],
                                       note=note, at=_now())
            s.add(row)
        return _out(ApprovalOut, row)

    # runs
    def create_run(self, project_id: str, config_id: str, preset: str, *, actor: Actor) -> RunOut:
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            self._config_row(s, project_id, config_id)
            row = db.RunRow(project_id=project_id, config_id=config_id, preset=preset,
                            status="queued", created_at=_now(), created_by=actor)
            s.add(row)
            s.flush()
            path = self.run_dir(project_id, row.id)
            path.mkdir(parents=True, exist_ok=True)
            row.artifacts_dir = str(path)
        return self._o(RunOut, row)

    def update_run(self, run_id: int, **fields) -> RunOut:
        with self._session() as s, s.begin():
            row = self._get(s, db.RunRow, run_id, "run")
            _set_fields(row, fields, _RUN_FIELDS, "run")
        return self._o(RunOut, row)

    def get_run(self, run_id: int) -> RunOut:
        with self._session() as s:
            return self._o(RunOut, self._get(s, db.RunRow, run_id, "run"))

    def list_runs(self, project_id: str) -> list[RunOut]:
        with self._session() as s:
            self._require_project(s, project_id)
            rows = s.scalars(select(db.RunRow).filter_by(project_id=project_id)
                             .order_by(db.RunRow.id.desc()))
            return [self._o(RunOut, r) for r in rows]

    def run_dir(self, project_id: str, run_id: int) -> Path:
        return self.project_dir(project_id) / "runs" / str(run_id)

    def has_successful_fit(self, project_id: str) -> bool:
        with self._session() as s:
            row = s.scalars(select(db.RunRow.id).filter_by(
                project_id=project_id, status="succeeded").limit(1)).first()
            return row is not None

    # jobs
    def create_job(self, project_id: str, kind: str, lane: str, payload: dict, *, actor: Actor,
                   run_id: int | None = None) -> JobOut:
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = db.JobRow(project_id=project_id, kind=kind, lane=lane, status="queued",
                            payload=payload, created_at=_now(), created_by=actor,
                            run_id=run_id)
            s.add(row)
            s.flush()
            workdir = self.project_dir(project_id) / "jobs" / str(row.id)
            workdir.mkdir(parents=True, exist_ok=True)
            row.workdir = str(workdir)
        return self._o(JobOut, row)

    def update_job(self, job_id: int, **fields) -> JobOut:
        with self._session() as s, s.begin():
            row = self._get(s, db.JobRow, job_id, "job")
            _set_fields(row, fields, _JOB_FIELDS, "job")
        return self._o(JobOut, row)

    def get_job(self, job_id: int) -> JobOut:
        with self._session() as s:
            return self._o(JobOut, self._get(s, db.JobRow, job_id, "job"))

    def list_jobs(self, project_id: str | None = None, *, active_only: bool = False,
                  limit: int = 100) -> list[JobOut]:
        q = select(db.JobRow).order_by(db.JobRow.id.desc()).limit(limit)
        if project_id is not None:
            q = q.filter_by(project_id=project_id)
        if active_only:
            q = q.where(db.JobRow.status.in_(_ACTIVE))
        with self._session() as s:
            return [self._o(JobOut, r) for r in s.scalars(q)]

    def next_queued_job(self, lane: str) -> JobOut | None:  # oldest queued on that lane
        with self._session() as s:
            row = s.scalars(select(db.JobRow).filter_by(lane=lane, status="queued")
                            .order_by(db.JobRow.id).limit(1)).first()
            return self._o(JobOut, row) if row else None

    def mark_interrupted(self) -> int:  # on startup: running/queued -> "interrupted"
        """Mark active runs, jobs and optimizations interrupted; returns the job count."""
        now = _now()
        with self._session() as s, s.begin():
            for table in (db.RunRow, db.JobRow):
                res = s.execute(update(table).where(table.status.in_(_ACTIVE))
                                .values(status="interrupted", finished_at=now))
                if table is db.JobRow:
                    count = res.rowcount
            s.execute(update(db.OptimizationRow).where(db.OptimizationRow.status.in_(_ACTIVE))
                      .values(status="interrupted"))
            s.execute(update(db.PriorProposalRow).where(db.PriorProposalRow.status == "pending")
                      .values(status="failed", error="interrupted: the server restarted"))
        return count

    # optimization scenarios (table db.OptimizationRow; status mirrors the optimize job)
    def create_optimization(self, project_id: str, run_id: int, name: str, request: dict, *,
                            actor: Actor) -> OptimizationOut:
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            run = self._get(s, db.RunRow, run_id, "run")
            if run.project_id != project_id:
                raise KeyError(f"unknown run {run_id!r}")
            row = db.OptimizationRow(project_id=project_id, run_id=run_id, name=name,
                                     status="queued", created_at=_now(), created_by=actor,
                                     request=request)
            s.add(row)
        return self._o(OptimizationOut, row)

    def update_optimization(self, optimization_id: int, **fields) -> OptimizationOut:
        """Allowed fields: name, status, job_id, result, error."""
        with self._session() as s, s.begin():
            row = self._get(s, db.OptimizationRow, optimization_id, "optimization")
            _set_fields(row, fields, _OPTIMIZATION_FIELDS, "optimization")
        return self._o(OptimizationOut, row)

    def get_optimization(self, optimization_id: int) -> OptimizationOut:
        with self._session() as s:
            return self._o(OptimizationOut, self._get(s, db.OptimizationRow, optimization_id,
                                                   "optimization"))

    def list_optimizations(self, project_id: str, run_id: int | None = None) -> list[OptimizationOut]:
        """Newest first."""
        q = select(db.OptimizationRow).filter_by(project_id=project_id)
        if run_id is not None:
            q = q.filter_by(run_id=run_id)
        with self._session() as s:
            self._require_project(s, project_id)
            return [self._o(OptimizationOut, r)
                    for r in s.scalars(q.order_by(db.OptimizationRow.id.desc()))]

    # timeline events
    def add_event(self, project_id: str, actor: Actor, type: str, data: dict) -> EventOut:
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = db.EventRow(project_id=project_id, ts=_now(), actor=actor, type=type,
                              data=data)
            s.add(row)
        return self._o(EventOut, row)

    def list_events(self, project_id: str, *, limit: int = 200,
                    after_id: int | None = None) -> list[EventOut]:
        """Newest first; with after_id, only events newer than it."""
        q = select(db.EventRow).filter_by(project_id=project_id)
        if after_id is not None:
            q = q.where(db.EventRow.id > after_id)
        with self._session() as s:
            rows = s.scalars(q.order_by(db.EventRow.id.desc()).limit(limit))
            return [self._o(EventOut, r) for r in rows]

    # client brief (versioned; latest = current)
    @staticmethod
    def _brief_out(row: db.BriefRow) -> BriefOut:
        return BriefOut(**{c.name: getattr(row, c.name) for c in row.__table__.columns if c.name != "id"})

    def get_brief(self, project_id: str, version: int | None = None) -> BriefOut | None:
        q = select(db.BriefRow).filter_by(project_id=project_id)
        q = q.filter_by(version=version) if version is not None else q.order_by(db.BriefRow.version.desc())
        with self._session() as s:
            self._require_project(s, project_id)
            row = s.scalars(q.limit(1)).first()
            if row is None and version is not None:
                raise KeyError(f"unknown brief version {version!r}")
            return self._brief_out(row) if row else None

    def list_briefs(self, project_id: str) -> list[BriefOut]:
        """Every version, newest first."""
        with self._session() as s:
            self._require_project(s, project_id)
            rows = s.scalars(select(db.BriefRow).filter_by(project_id=project_id)
                             .order_by(db.BriefRow.version.desc()))
            return [self._brief_out(r) for r in rows]

    def save_brief(self, project_id: str, body: ClientBrief, *, actor: Actor,
                   approve: bool = False) -> BriefOut:
        """New version (draft, or approved by `actor` when approve=True)."""
        now = _now()
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            last = s.scalars(select(db.BriefRow.version).filter_by(project_id=project_id)
                             .order_by(db.BriefRow.version.desc()).limit(1)).first()
            row = db.BriefRow(project_id=project_id, version=(last or 0) + 1,
                              status="approved" if approve else "draft",
                              body=body.model_dump(mode="json"), created_at=now, created_by=actor,
                              approved_at=now if approve else None, approved_by=actor if approve else None)
            s.add(row)
        return self._brief_out(row)

    def approve_brief(self, project_id: str, version: int, *, actor: Actor) -> BriefOut:
        with self._session() as s, s.begin():
            row = s.scalars(select(db.BriefRow).filter_by(project_id=project_id, version=version)).first()
            if row is None:
                raise KeyError(f"unknown brief version {version!r}")
            if row.status != "approved":
                row.status, row.approved_at, row.approved_by = "approved", _now(), actor
        return self._brief_out(row)

    # expectations
    @staticmethod
    def _expectation_out(row: db.ExpectationRow) -> ExpectationOut:
        return ExpectationOut(**row.body, id=row.id, project_id=row.project_id, active=row.active,
                              created_at=row.created_at, created_by=row.created_by,
                              updated_at=row.updated_at)

    def list_expectations(self, project_id: str, *, include_inactive: bool = False) -> list[ExpectationOut]:
        q = select(db.ExpectationRow).filter_by(project_id=project_id)
        if not include_inactive:
            q = q.filter_by(active=True)
        with self._session() as s:
            self._require_project(s, project_id)
            return [self._expectation_out(r) for r in s.scalars(q.order_by(db.ExpectationRow.id))]

    def get_expectation(self, project_id: str, expectation_id: int) -> ExpectationOut:
        with self._session() as s:
            row = self._get(s, db.ExpectationRow, expectation_id, "expectation", id=expectation_id,
                            project_id=project_id)
            return self._expectation_out(row)

    def add_expectations(self, project_id: str, items: list[Expectation], *,
                         actor: Actor) -> list[ExpectationOut]:
        now = _now()
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            rows = [db.ExpectationRow(project_id=project_id, active=True, body=e.model_dump(mode="json"),
                                      created_at=now, created_by=actor, updated_at=now) for e in items]
            s.add_all(rows)
        return [self._expectation_out(r) for r in rows]

    def update_expectation(self, project_id: str, expectation_id: int, body: Expectation, *,
                           active: bool | None = None) -> ExpectationOut:
        with self._session() as s, s.begin():
            row = self._get(s, db.ExpectationRow, expectation_id, "expectation", id=expectation_id,
                            project_id=project_id)
            row.body = body.model_dump(mode="json")
            if active is not None:
                row.active = active
            row.updated_at = _now()
        return self._expectation_out(row)

    def set_expectations_active(self, project_id: str, ids: list[int], active: bool) -> list[ExpectationOut]:
        with self._session() as s, s.begin():
            rows = list(s.scalars(select(db.ExpectationRow).filter_by(project_id=project_id)
                                  .where(db.ExpectationRow.id.in_(ids))))
            missing = set(ids) - {r.id for r in rows}
            if missing:
                raise KeyError(f"unknown expectation(s) {sorted(missing)}")
            now = _now()
            for r in rows:
                r.active, r.updated_at = active, now
        return [self._expectation_out(r) for r in rows]

    # reference models (table db.ReferenceRow; body = core.reference.ReferenceModel)
    @staticmethod
    def _reference_out(row: db.ReferenceRow) -> ReferenceOut:
        return ReferenceOut(id=row.id, project_id=row.project_id, name=row.name, layout=row.layout, body=row.body,
                            created_at=row.created_at, created_by=row.created_by, updated_at=row.updated_at)

    def add_reference(self, project_id: str, name: str, body: dict, *, layout: str, actor: Actor) -> ReferenceOut:
        now = _now()
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = db.ReferenceRow(project_id=project_id, name=name, layout=layout, body=body, created_at=now,
                                  created_by=actor, updated_at=now)
            s.add(row)
        return self._reference_out(row)

    def list_references(self, project_id: str) -> list[ReferenceOut]:
        with self._session() as s:
            self._require_project(s, project_id)
            q = select(db.ReferenceRow).filter_by(project_id=project_id).order_by(db.ReferenceRow.id.desc())
            return [self._reference_out(r) for r in s.scalars(q)]

    def get_reference(self, project_id: str, reference_id: int) -> ReferenceOut:
        with self._session() as s:
            return self._reference_out(self._get(s, db.ReferenceRow, reference_id, "reference", id=reference_id,
                                                 project_id=project_id))

    def update_reference(self, project_id: str, reference_id: int, *, name: str | None = None,
                         body: dict | None = None) -> ReferenceOut:
        with self._session() as s, s.begin():
            row = self._get(s, db.ReferenceRow, reference_id, "reference", id=reference_id, project_id=project_id)
            if name is not None:
                row.name = name
            if body is not None:
                row.body = body
            row.updated_at = _now()
        return self._reference_out(row)

    def delete_reference(self, project_id: str, reference_id: int) -> None:
        with self._session() as s, s.begin():
            s.delete(self._get(s, db.ReferenceRow, reference_id, "reference", id=reference_id,
                               project_id=project_id))

    # per-project settings (taxonomy overrides, defaults_seeded)
    def get_project_settings(self, project_id: str) -> dict:
        with self._session() as s:
            self._require_project(s, project_id)
            row = s.get(db.ProjectSettingsRow, project_id)
            return dict(row.data) if row else {}

    def update_project_settings(self, project_id: str, **fields) -> dict:
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = s.get(db.ProjectSettingsRow, project_id)
            data = {**(row.data if row else {}), **fields}
            if row is None:
                s.add(db.ProjectSettingsRow(project_id=project_id, data=data, updated_at=_now()))
            else:
                row.data, row.updated_at = data, _now()
            return data

    def seed_expectations(self, project_id: str, defaults: list[Expectation]) -> bool:
        """Copy company defaults into the project once (one transaction); True if it seeded."""
        now = _now()
        with self._session() as s, s.begin():
            self._require_project(s, project_id)
            row = s.get(db.ProjectSettingsRow, project_id)
            if row is not None and row.data.get("defaults_seeded"):
                return False
            s.add_all([db.ExpectationRow(project_id=project_id, active=True, body=e.model_dump(mode="json"),
                                         created_at=now, created_by="system", updated_at=now)
                       for e in defaults])
            data = {**(row.data if row else {}), "defaults_seeded": True}
            if row is None:
                s.add(db.ProjectSettingsRow(project_id=project_id, data=data, updated_at=now))
            else:
                row.data, row.updated_at = data, now
            return True

    # prior proposals
    def create_proposal(self, project_id: str, config_id: str, source: str, *, actor: Actor,
                        instructions: str = "", brief_version: int | None = None,
                        status: str = "pending") -> PriorProposalOut:
        with self._session() as s, s.begin():
            self._config_row(s, project_id, config_id)
            row = db.PriorProposalRow(project_id=project_id, config_id=config_id, source=source,
                                      status=status, items=[], notes=[], instructions=instructions,
                                      brief_version=brief_version, created_at=_now(), created_by=actor)
            s.add(row)
        return _out(PriorProposalOut, row)

    def update_proposal(self, proposal_id: int, **fields) -> PriorProposalOut:
        with self._session() as s, s.begin():
            row = self._get(s, db.PriorProposalRow, proposal_id, "proposal")
            _set_fields(row, fields, _PROPOSAL_FIELDS, "proposal")
        return _out(PriorProposalOut, row)

    def get_proposal(self, project_id: str, proposal_id: int) -> PriorProposalOut:
        with self._session() as s:
            row = self._get(s, db.PriorProposalRow, proposal_id, "proposal", id=proposal_id,
                            project_id=project_id)
            return _out(PriorProposalOut, row)

    def list_proposals(self, project_id: str, config_id: str | None = None) -> list[PriorProposalOut]:
        """Newest first; config_id matches the base or the candidate config."""
        q = select(db.PriorProposalRow).filter_by(project_id=project_id)
        if config_id is not None:
            q = q.where((db.PriorProposalRow.config_id == config_id)
                        | (db.PriorProposalRow.candidate_config_id == config_id))
        with self._session() as s:
            self._require_project(s, project_id)
            return [_out(PriorProposalOut, r) for r in s.scalars(q.order_by(db.PriorProposalRow.id.desc()))]

    # experiments (S5)
    def add_experiment(self, project_id: str, *, name: str, goal: str, base_config_id: str, max_fits: int,
                       confirm_reserve: int, screen_preset: str, confirm_preset: str, autopilot: bool,
                       actor: Actor, status: str = "running", prior_freedom: str = "envelope",
                       lock_media: bool = False) -> ExperimentOut:
        with self._session() as s, s.begin():
            self._config_row(s, project_id, base_config_id)
            now = _now()
            row = db.ExperimentRow(project_id=project_id, name=name, goal=goal, base_config_id=base_config_id,
                                   max_fits=max_fits, confirm_reserve=confirm_reserve,
                                   screen_preset=screen_preset, confirm_preset=confirm_preset,
                                   autopilot=autopilot, prior_freedom=prior_freedom, lock_media=lock_media,
                                   status=status, shortlist=[], created_at=now,
                                   created_by=actor, updated_at=now)
            s.add(row)
        return _out(ExperimentOut, row)

    def get_experiment(self, project_id: str, experiment_id: int) -> ExperimentOut:
        with self._session() as s:
            return _out(ExperimentOut, self._get(s, db.ExperimentRow, experiment_id, "experiment",
                                                 id=experiment_id, project_id=project_id))

    def list_experiments(self, project_id: str) -> list[ExperimentOut]:
        with self._session() as s:
            self._require_project(s, project_id)
            rows = s.scalars(select(db.ExperimentRow).filter_by(project_id=project_id)
                             .order_by(db.ExperimentRow.id.desc()))
            return [_out(ExperimentOut, r) for r in rows]

    def update_experiment(self, experiment_id: int, **fields) -> ExperimentOut:
        with self._session() as s, s.begin():
            row = self._get(s, db.ExperimentRow, experiment_id, "experiment")
            _set_fields(row, fields, _EXPERIMENT_FIELDS, "experiment")
            row.updated_at = _now()
        return _out(ExperimentOut, row)

    def add_scenario(self, experiment_id: int, *, batch: int, name: str, hypothesis: str, changes: dict,
                     actor: Actor) -> ScenarioOut:
        with self._session() as s, s.begin():
            exp = self._get(s, db.ExperimentRow, experiment_id, "experiment")
            now = _now()
            row = db.ExperimentScenarioRow(experiment_id=experiment_id, project_id=exp.project_id, batch=batch,
                                           name=name, hypothesis=hypothesis, changes=changes, created_by=actor,
                                           status="queued", notes=[], created_at=now, updated_at=now)
            s.add(row)
            exp.updated_at = now
        return _out(ScenarioOut, row)

    def get_scenario(self, scenario_id: int) -> ScenarioOut:
        with self._session() as s:
            return _out(ScenarioOut, self._get(s, db.ExperimentScenarioRow, scenario_id, "scenario"))

    def list_scenarios(self, experiment_id: int) -> list[ScenarioOut]:
        with self._session() as s:
            rows = s.scalars(select(db.ExperimentScenarioRow).filter_by(experiment_id=experiment_id)
                             .order_by(db.ExperimentScenarioRow.id))
            return [_out(ScenarioOut, r) for r in rows]

    def update_scenario(self, scenario_id: int, **fields) -> ScenarioOut:
        with self._session() as s, s.begin():
            row = self._get(s, db.ExperimentScenarioRow, scenario_id, "scenario")
            _set_fields(row, fields, _SCENARIO_FIELDS, "scenario")
            row.updated_at = _now()
        return _out(ScenarioOut, row)
