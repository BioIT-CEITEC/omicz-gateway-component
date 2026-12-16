"""
Resolving a transfer conflict: files that changed (or were deleted) after they were sent.

The S3 proxy refuses overwrites, so a changed file can never replace its copy in the TRE.
A person looks at the changed files on the run page and picks one of:

  send_new_revision  every changed file is sent again under a new name, <name>.rev<N>.<ext>
                     (dir_stability.revision_path); N goes up each time the same file changes
                     after it was sent. The manifest lists the new digest. A deleted file
                     is left out of the manifest; if it comes back it is sent as the next revision.
  keep_tre_version   the copies already in the TRE stay as they are: local changes to these
                     files are ignored from now on and the manifest lists the digests that were sent.

Either way the run continues on its own:
  directory stability → back to "running": the changed directories wait until they are quiet
                        again, and the run is finalized when the whole folder is quiet, as before
  other methods       → "running_finished", then checksum → upload → verify (auto) or the
                        "Send to TRE" button (manual)
"""
import os
from datetime import datetime

from services import dir_stability
from core.logger import get_logger

logger = get_logger("conflict")

SEND_NEW_REVISION = "send_new_revision"
KEEP_TRE_VERSION  = "keep_tre_version"
CHOICES = (SEND_NEW_REVISION, KEEP_TRE_VERSION)


def changed_files(run, sequencer, db) -> dict:
    """
    Live list of sent files that no longer match what was sent, for the run page.
    {"accessible": bool, "modified": [...], "deleted": [...], "folders": [{"folder", "count"}]}
    Each modified entry: {"path", "sent_size", "size", "size_changed", "revision", "next_name"};
    each deleted entry: {"path", "sent_size", "revision"}.
    """
    from db.models.run_files import RunFiles

    run_folder = os.path.join(sequencer.location, run.name)
    if not os.path.isdir(run_folder):
        return {"accessible": False, "modified": [], "deleted": [], "folders": []}

    rows    = {f.rel_path: f for f in db.query(RunFiles).filter(RunFiles.run_uuid == run.uuid,
                                                                  RunFiles.uploaded == True,
                                                                  RunFiles.kept == False).all()}
    current = dir_stability.scan_tree(run_folder, sequencer.exclusions or [])
    modified, deleted = dir_stability.diff_uploaded(current, {rel: (f.size, f.mtime_ns) for rel, f in rows.items()})

    folders: dict[str, int] = {}
    for rel in modified + deleted:
        folder = rel.rpartition("/")[0] or "."
        folders[folder] = folders.get(folder, 0) + 1

    return {
        "accessible": True,
        "modified": [{
            "path":         rel,
            "sent_size":    rows[rel].size,
            "size":         current[rel][0],
            "size_changed": current[rel][0] != rows[rel].size,
            "revision":     rows[rel].revision,
            "next_name":    dir_stability.revision_path(rel, rows[rel].revision + 1),
        } for rel in modified],
        "deleted": [{"path": rel, "sent_size": rows[rel].size, "revision": rows[rel].revision} for rel in deleted],
        "folders": [{"folder": k, "count": v} for k, v in sorted(folders.items(), key=lambda kv: (-kv[1], kv[0]))],
    }


def resolve(run, sequencer, db, choice: str, by: str | None = None, now: datetime | None = None) -> tuple[str, str | None]:
    """
    Apply a person's choice to a run in transfer_conflict.
    Returns (history detail, event to publish or None). The caller publishes the event.
    Raises ValueError for an unknown choice.
    """
    from db.models.run_files import RunFiles
    from db.models.run_directories import RunDirectories
    from db.repositories.runs_status_history import add_run_status_history

    if choice not in CHOICES:
        raise ValueError(f"unknown choice '{choice}'")
    now = now or datetime.now()

    info  = changed_files(run, sequencer, db)
    paths = [m["path"] for m in info["modified"]] + [d["path"] for d in info["deleted"]]
    rows  = db.query(RunFiles).filter(RunFiles.run_uuid == run.uuid, RunFiles.rel_path.in_(paths)).all() if paths else []

    for f in rows:
        if choice == SEND_NEW_REVISION:
            # the old copy stays in the TRE inbox until the run is confirmed, so the manifest must
            # list its digest too (the TRE fails a folder with an object whose hash is not listed)
            if f.uploaded and not f.confirmed:
                f.replaced_sha256 = "\n".join(filter(None, [f.replaced_sha256, f.sha256]))
            f.revision  = (f.revision or 1) + 1
            f.uploaded  = False
            f.confirmed = False
        else:
            f.kept = True

    # changed directories wait until they are quiet again; a queued directory whose upload
    # event was dropped while the run was on hold is queued again by the watcher
    for d in db.query(RunDirectories).filter(RunDirectories.run_uuid == run.uuid,
                                              RunDirectories.state.in_([dir_stability.CONFLICT, dir_stability.QUEUED])).all():
        d.state, d.detail, d.progress, d.stable_since = dir_stability.WAITING, None, None, now

    run.checksum_file = None   # the manifest must be written again with the new digests
    event = None
    if sequencer.type and sequencer.type.completion_method == "directory_stability":
        run.status = "running"
    else:
        run.status = "running_finished"
        if sequencer.sent_to_tre == "auto":
            event = "run_checksum_requested"
    db.commit()

    n = len(rows)
    if choice == SEND_NEW_REVISION:
        sample = next((m["next_name"] for m in info["modified"]), None)
        detail = f"{n} changed file(s) will be sent again as a new revision" + (f" (e.g. {sample})" if sample else "") + "."
    else:
        detail = f"Kept the version already in the TRE for {n} changed file(s); local changes to them are ignored."
    if by:
        detail += f" Chosen by {by}."
    add_run_status_history(run_uuid=run.uuid, status=run.status, db=db, detail=detail)
    logger.info(f"run '{run.name}': conflict resolved ({choice}, {n} file(s)) by {by or 'unknown'} → {run.status}")
    return detail, event
