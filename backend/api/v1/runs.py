import os
from uuid import UUID

from fastapi import APIRouter, Depends, status, Query, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from schemas.runs import ShowRun
from schemas.runs_status_history import ShowRunsStatusHistory
from schemas.run_directories import ShowRunDirectory
from db.models.run_directories import RunDirectories
from db.models.runs import Runs
from schemas.pagination import PaginatedResponse
from db.session import get_db
from db.repositories.runs import get_all_runs, count_runs, get_run_by_uuid, get_runs_by_sequencer, delete_run, get_queued_runs, count_queued_runs, get_failed_pipeline_runs
from db.repositories.runs_status_history import get_run_history, add_run_status_history
from db.models.sequencers import Sequencers
from services.publisher import publish
from services.tre import check_verify_status
from services import conflict as conflict_service
from api.deps import require_user
from db.models.users import Users
from core.config import settings

router = APIRouter()


@router.get("/", response_model=PaginatedResponse[ShowRun])
def list_runs(
    skip: int = Query(default=settings.PAGINATION_DEFAULT_SKIP, ge=0),
    limit: int = Query(default=settings.PAGINATION_DEFAULT_LIMIT, ge=1, le=settings.PAGINATION_MAX_LIMIT),
    status: list[str] | None = Query(default=None),
    search: str | None = Query(default=None),
    order: str = Query(default="desc", pattern="^(asc|desc)$"),
    sequencer_uuid: UUID | None = Query(default=None),
    db: Session = Depends(get_db),
):
    return PaginatedResponse(
        total=count_runs(db=db, statuses=status, search=search, sequencer_uuid=sequencer_uuid),
        skip=skip,
        limit=limit,
        results=get_all_runs(db=db, skip=skip, limit=limit, statuses=status, search=search, order=order, sequencer_uuid=sequencer_uuid),
    )


# NOTE: fixed-path routes must come before /{uuid}
@router.get("/queue", response_model=PaginatedResponse[ShowRun])
def get_queue(skip: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=100), db: Session = Depends(get_db)):
    """Returns paginated runs currently in the pipeline (queued + active)."""
    return PaginatedResponse(
        total=count_queued_runs(db=db),
        skip=skip,
        limit=limit,
        results=get_queued_runs(db=db, skip=skip, limit=limit),
    )


@router.get("/queue/directories")
def get_queue_directories(db: Session = Depends(get_db)):
    """
    Directory-stability folders being sent, or waiting to be sent, while their run is
    still acquiring data. Their run stays 'running', so the run queue above does not list them.
    """
    rows = (
        db.query(RunDirectories, Runs.name, Sequencers.name)
        .join(Runs, Runs.uuid == RunDirectories.run_uuid)
        .outerjoin(Sequencers, Sequencers.uuid == Runs.sequencer_uuid)
        .filter(RunDirectories.state.in_(["uploading", "queued"]), Runs.is_deleted == False)
        .order_by((RunDirectories.state != "uploading"), RunDirectories.updated_at.asc())
        .all()
    )
    return [
        {
            "run_uuid":       str(d.run_uuid),
            "run_name":       run_name,
            "sequencer_name": sequencer_name,
            "name":           d.name,
            "state":          d.state,
            "file_count":     d.file_count,
            "total_bytes":    d.total_bytes,
            "progress":       d.progress,
            "updated_at":     d.updated_at.isoformat() if d.updated_at else None,
        }
        for d, run_name, sequencer_name in rows
    ]


@router.get("/active-transfers")
def active_transfers(db: Session = Depends(get_db)):
    """
    Work a worker restart would interrupt: runs being checksummed or uploaded, and
    directory uploads in progress. Used by the one-click update to warn first.
    (Queued runs and runs waiting for TRE confirmation survive a restart.)
    """
    runs = (
        db.query(Runs.name, Runs.status)
        .filter(Runs.status.in_(["checksumming", "moving"]), Runs.is_deleted == False)
        .all()
    )
    dirs = (
        db.query(Runs.name, RunDirectories.name)
        .join(Runs, Runs.uuid == RunDirectories.run_uuid)
        .filter(RunDirectories.state == "uploading")
        .all()
    )
    return {
        "count": len(runs) + len(dirs),
        "runs": [{"name": n, "status": s} for n, s in runs],
        "directories": [f"{run}/{d}" for run, d in dirs],
    }


@router.get("/failed", response_model=list[ShowRun])
def get_failed(db: Session = Depends(get_db)):
    """Returns recently-failed pipeline runs (move_failed, verify_failed, failed)."""
    return get_failed_pipeline_runs(db=db)


@router.get("/sequencer/{sequencer_uuid}", response_model=list[ShowRun])
def list_runs_by_sequencer(sequencer_uuid: UUID, db: Session = Depends(get_db)):
    return get_runs_by_sequencer(sequencer_uuid=sequencer_uuid, db=db)


# NOTE: /{uuid}/history must be before /{uuid} — otherwise FastAPI matches "history" as a UUID path param
@router.get("/{uuid}/history", response_model=list[ShowRunsStatusHistory])
def get_history(uuid: UUID, db: Session = Depends(get_db)):
    return get_run_history(run_uuid=uuid, db=db)


@router.get("/{uuid}/directories", response_model=list[ShowRunDirectory])
def list_directories(uuid: UUID, db: Session = Depends(get_db)):
    """Top-level directories tracked by directory stability, newest first (empty for other completion methods)."""
    get_run_by_uuid(uuid=uuid, db=db)
    return db.query(RunDirectories).filter(RunDirectories.run_uuid == uuid)\
             .order_by(RunDirectories.created_at.desc(), RunDirectories.name.desc()).all()


@router.post("/directories/{dir_uuid}/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_directory(dir_uuid: UUID, db: Session = Depends(get_db)):
    """Re-queue a directory whose early upload failed. Only while the run is still running."""
    row = db.query(RunDirectories).filter(RunDirectories.uuid == dir_uuid).first()
    if not row:
        raise HTTPException(status_code=404, detail="Directory not found")
    run = get_run_by_uuid(uuid=row.run_uuid, db=db)
    if row.state != "failed" or run.status != "running":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot retry: directory is '{row.state}', run is '{run.status}'"
        )
    row.state  = "queued"
    row.detail = None
    db.commit()
    publish("run_directory_upload_requested", run.name, run.sequencer_uuid, directory=row.name)
    return {"detail": "Queued"}


def _run_and_sequencer(uuid: UUID, db: Session):
    run = get_run_by_uuid(uuid=uuid, db=db)
    sequencer = db.query(Sequencers).filter(Sequencers.uuid == run.sequencer_uuid).first()
    if not sequencer:
        raise HTTPException(status_code=404, detail="Sequencer not found")
    return run, sequencer


@router.get("/{uuid}/root-files")
def get_root_files(uuid: UUID, db: Session = Depends(get_db)):
    """Files directly in the run folder and whether each was sent (directory stability sends them at finalization)."""
    from services import dir_stability
    run, sequencer = _run_and_sequencer(uuid, db)
    return dir_stability.root_files(run, sequencer, db)


@router.get("/{uuid}/conflict")
def get_conflict(uuid: UUID, db: Session = Depends(get_db)):
    """
    Sent files of this run that changed or were deleted since they were sent (compared live).
    Only meaningful in transfer_conflict; any other status returns empty lists.
    """
    run, sequencer = _run_and_sequencer(uuid, db)
    if run.status != "transfer_conflict":
        return {"status": run.status, "accessible": True, "modified": [], "deleted": [], "folders": []}
    return {"status": run.status, **conflict_service.changed_files(run, sequencer, db)}


class ResolveConflict(BaseModel):
    choice: str   # send_new_revision | keep_tre_version


@router.post("/{uuid}/conflict/resolve", status_code=status.HTTP_202_ACCEPTED)
def resolve_conflict(uuid: UUID, body: ResolveConflict, db: Session = Depends(get_db), user: Users = Depends(require_user)):
    """Apply a person's choice to a run in transfer_conflict; the run then continues on its own."""
    run, sequencer = _run_and_sequencer(uuid, db)
    if run.status != "transfer_conflict":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Cannot resolve: run is '{run.status}'")
    if body.choice not in conflict_service.CHOICES:
        raise HTTPException(status_code=422, detail=f"choice must be one of {', '.join(conflict_service.CHOICES)}")
    if not os.path.isdir(os.path.join(sequencer.location, run.name)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Run folder is not accessible — cannot compare the files")
    by = " ".join(p for p in (user.first_name, user.last_name) if p) or user.username
    detail, event = conflict_service.resolve(run, sequencer, db, body.choice, by=by)
    if event:
        publish(event, run.name, run.sequencer_uuid)
    return {"detail": detail, "status": run.status}


@router.get("/{uuid}/verify-check")
def verify_check(uuid: UUID, db: Session = Depends(get_db)):
    """
    Single-shot check of the TRE checksums bucket for this run.
    Does NOT start or affect the pipeline — purely diagnostic.

    Returns:
      {"status": "no_checksum_file"}  — .CHECKSUM file not found in run folder (need Re-upload)
      {"status": "pending"}           — .CHECKSUM uploaded but TRE hasn't processed it yet
      {"status": "success"}           — TRE confirmed receipt
      {"status": "failed", "detail"}  — TRE reported an error
      {"status": "error",  "detail"}  — unexpected S3/network problem
    """
    run = get_run_by_uuid(uuid=uuid, db=db)
    sequencer = db.query(Sequencers).filter(Sequencers.uuid == run.sequencer_uuid).first()
    if not sequencer:
        raise HTTPException(status_code=404, detail="Sequencer not found")

    checksum_filename = run.checksum_file
    if not checksum_filename:
        return {"status": "no_checksum_file", "detail": "Checksum filename not stored in DB — run Re-upload to regenerate"}

    result = check_verify_status(checksum_filename)
    result["checksum_file"] = checksum_filename
    return result


@router.get("/{uuid}", response_model=ShowRun)
def get_run(uuid: UUID, db: Session = Depends(get_db)):
    return get_run_by_uuid(uuid=uuid, db=db)


@router.post("/{uuid}/start-upload", status_code=status.HTTP_202_ACCEPTED)
def start_upload(uuid: UUID, db: Session = Depends(get_db)):
    """
    Manual trigger: start checksum generation then upload to TRE.
    Sets status to 'queued' immediately so the UI reflects the pending state.
    """
    run = get_run_by_uuid(uuid=uuid, db=db)
    # transfer_conflict is resolved with POST /{uuid}/conflict/resolve, not here
    if run.status not in ("running_finished", "move_failed", "verify_failed", "failed"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot start upload: run is '{run.status}'"
        )
    prev_status = run.status
    if prev_status == "verify_failed":
        # Skip queued — go straight to verifying so any stale run_upload_requested
        # events in the queue are discarded by the upload handler guard.
        # The worker's verifier thread polls every 'verifying' run; the new history
        # entry restarts its wait. No queue message needed.
        run.status = "verifying"
        db.commit()
        db.refresh(run)
        add_run_status_history(run_uuid=run.uuid, status="verifying", db=db)
    else:
        run.status = "queued"
        run.checksum_file = None  # clear stale checksum so worker re-checksums from scratch
        db.commit()
        db.refresh(run)
        add_run_status_history(run_uuid=run.uuid, status="queued", db=db)
        publish("run_checksum_requested", run.name, run.sequencer_uuid)
    return {"detail": "Queued"}


@router.post("/{uuid}/recheck", status_code=status.HTTP_202_ACCEPTED)
def recheck(uuid: UUID, db: Session = Depends(get_db)):
    """
    Force a fresh checksum after verify_failed.
    Deletes the existing .CHECKSUM file and restarts the full pipeline.
    """
    run = get_run_by_uuid(uuid=uuid, db=db)
    if run.status not in ("verify_failed", "failed"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot recheck: run is '{run.status}'"
        )
    run.status = "queued"
    db.commit()
    db.refresh(run)
    add_run_status_history(run_uuid=run.uuid, status="queued", db=db)
    publish("run_rechecksum_requested", run.name, run.sequencer_uuid)
    return {"detail": "Queued"}


@router.post("/{uuid}/cancel-upload", status_code=status.HTTP_200_OK)
def cancel_upload(uuid: UUID, db: Session = Depends(get_db)):
    """
    Force a run in 'queued' or 'moving' back to 'move_failed'.
    A running upload notices within a few seconds and stops; files already sent are kept,
    so a retry via start-upload resumes from there.
    """
    run = get_run_by_uuid(uuid=uuid, db=db)
    if run.status not in ("queued", "moving"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot cancel: run is '{run.status}', expected 'queued' or 'moving'"
        )
    run.status = "move_failed"
    db.commit()
    db.refresh(run)
    add_run_status_history(run_uuid=run.uuid, status="move_failed", detail="Cancelled by user", db=db)
    return {"detail": "Reset to move_failed"}


@router.delete("/{uuid}", status_code=status.HTTP_200_OK)
def soft_delete_run(uuid: UUID, db: Session = Depends(get_db)):
    return delete_run(uuid=uuid, db=db)
