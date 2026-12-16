"""
Directory stability completion method.

A run folder is treated as a set of top-level directories:

    RUN_009/
        DIR1/...        ← sent on its own once quiet for dir_stability_minutes
        DIR2/...
        RunInfo.xml     ← root-level files wait for finalization

Each watcher pass scans the run folder once and fingerprints every top-level
directory from (relative path, size, mtime_ns) of the files inside it. A
directory whose fingerprint has not changed for dir_stability_minutes is
queued for upload (sent_to_tre=auto only). When the fingerprint of the whole
run has not changed for run_stability_minutes, run_completed is published and
the normal checksum → upload → verify pipeline finalizes the run, reusing the
digests of files that were already sent.

The S3 proxy refuses overwrites, so a file that is modified or deleted after
it was sent cannot be fixed by re-sending. That directory is marked
"conflict" and the run goes to "transfer_conflict" until a person acts
(services/conflict.py): send the changed files again as a new revision under
a new name (<name>.rev2.<ext>, see revision_path), or keep the version that
is already in the TRE.
New files appearing in an already-sent directory are not a conflict: the
directory goes back to "waiting" and only the new files are sent later.
"""
import hashlib
import os
from datetime import datetime, timedelta

from services.checksum import BUILTIN_EXCLUSIONS, CHECKSUM_FILENAME, _is_excluded
from core.logger import get_logger

logger = get_logger("dir_stability")

# directory states
WAITING   = "waiting"
QUEUED    = "queued"
UPLOADING = "uploading"
SENT      = "sent"
FAILED    = "failed"
CONFLICT  = "conflict"

RUN_CONFLICT_STATUS = "transfer_conflict"

_MAX_FILES_IN_DETAIL = 5


def _is_checksum_file(name: str) -> bool:
    return name == CHECKSUM_FILENAME or name.endswith(".CHECKSUM")


def scan_tree(folder: str, exclusions: list[str], prefix: str = "") -> dict[str, tuple[int, int]]:
    """
    Walk folder and return {relative_path: (size, mtime_ns)} for every file.
    Paths are "/" separated and prefixed with `prefix` (e.g. "DIR1") so they are
    relative to the run folder. Excluded files and .CHECKSUM files are skipped.
    Files that disappear between listing and stat are skipped silently.
    """
    all_exclusions = BUILTIN_EXCLUSIONS + (exclusions or [])
    listing: dict[str, tuple[int, int]] = {}
    for root, dirs, files in os.walk(folder):
        rel_root = os.path.relpath(root, folder).replace(os.sep, "/")
        rel_root = "" if rel_root == "." else rel_root
        for filename in files:
            if _is_checksum_file(filename):
                continue
            rel = f"{rel_root}/{filename}" if rel_root else filename
            if prefix:
                rel = f"{prefix}/{rel}"
            if _is_excluded(rel, all_exclusions):
                continue
            try:
                st = os.stat(os.path.join(root, filename))
            except OSError:
                continue
            listing[rel] = (st.st_size, st.st_mtime_ns)
    return listing


def split_top_level(listing: dict[str, tuple[int, int]]) -> tuple[dict[str, dict], dict[str, tuple[int, int]]]:
    """Split a run listing into ({top_dir: sub_listing}, root_files)."""
    dirs: dict[str, dict] = {}
    root_files: dict[str, tuple[int, int]] = {}
    for rel, meta in listing.items():
        head, sep, _ = rel.partition("/")
        if sep:
            dirs.setdefault(head, {})[rel] = meta
        else:
            root_files[rel] = meta
    return dirs, root_files


def fingerprint(listing: dict[str, tuple[int, int]]) -> str:
    """Order-independent sha1 over (path, size, mtime_ns). Empty listing has a stable fingerprint."""
    h = hashlib.sha1()
    for rel in sorted(listing):
        size, mtime_ns = listing[rel]
        h.update(f"{rel}\0{size}\0{mtime_ns}\n".encode())
    return h.hexdigest()


def diff_uploaded(current: dict[str, tuple[int, int]], uploaded: dict[str, tuple[int, int]]) -> tuple[list[str], list[str]]:
    """
    Compare the current files of a directory with the files already uploaded from it.
    Returns (modified, deleted). New files are not reported — they can still be sent.
    """
    modified = sorted(rel for rel, meta in uploaded.items() if rel in current and current[rel] != meta)
    deleted  = sorted(rel for rel in uploaded if rel not in current)
    return modified, deleted


def revision_path(rel: str, revision: int) -> str:
    """
    Name a file is sent under. Revision 1 is the file's own name; a later revision gets
    ".rev<N>" before the first dot of the file name, so it sits next to the earlier copy:
        Alignment/L1R01C01S1.aln, 2 → Alignment/L1R01C01S1.rev2.aln
        reads/R1.fastq.gz, 3        → reads/R1.rev3.fastq.gz
        RunInfo, 2                  → RunInfo.rev2
    """
    if not revision or revision <= 1:
        return rel
    head, sep, name = rel.rpartition("/")
    stem, dot, ext = name.partition(".")
    if not stem:   # ".hidden" — no stem to put the suffix after
        stem, dot, ext = name, "", ""
    return f"{head}{sep}{stem}.rev{revision}{dot}{ext}"


def _file_list(label: str, files: list[str]) -> str:
    shown = ", ".join(files[:_MAX_FILES_IN_DETAIL])
    more  = len(files) - _MAX_FILES_IN_DETAIL
    return f"{label} ({len(files)}): {shown}" + (f" … and {more} more" if more > 0 else "")


_RESOLVE_HINT = ("Uploaded files cannot be overwritten in the TRE. On the run page, send the changed files "
                 "as a new revision, or keep the version that is already in the TRE.")


def conflict_detail(directory: str, modified: list[str], deleted: list[str]) -> str:
    lines = [f"Directory '{directory}' changed after it was sent to the TRE."]
    if modified:
        lines.append(_file_list("Modified", modified))
    if deleted:
        lines.append(_file_list("Deleted", deleted))
    lines.append(_RESOLVE_HINT)
    return "\n".join(lines)


def run_conflict_detail(modified: list[str], deleted: list[str]) -> str:
    """Run-level counterpart of conflict_detail: sent files that changed, found when the run finishes."""
    lines = ["Files changed after they were sent to the TRE."]
    if modified:
        lines.append(_file_list("Modified", modified))
    if deleted:
        lines.append(_file_list("Deleted", deleted))
    lines.append(_RESOLVE_HINT)
    return "\n".join(lines)


def root_files(run, sequencer, db) -> dict:
    """
    Files directly in the run folder (not inside a top-level directory), for the run page.
    Directory stability sends directories early, but these only at finalization.
    Only the top level is listed — no walk through the directories.
    Each file: {"name", "size", "state"} with state sent | changed (sent, then modified) | waiting.
    The group state: changed if any file changed, sent if every file is sent, otherwise waiting.
    """
    from db.models.run_files import RunFiles

    run_folder = os.path.join(sequencer.location, run.name)
    empty = {"accessible": False, "state": None, "count": 0, "sent_count": 0, "total_bytes": 0, "files": []}
    if not os.path.isdir(run_folder):
        return empty

    rules = BUILTIN_EXCLUSIONS + (sequencer.exclusions or [])
    current: dict[str, tuple[int, int]] = {}
    try:
        for entry in os.scandir(run_folder):
            if not entry.is_file() or _is_checksum_file(entry.name) or _is_excluded(entry.name, rules):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            current[entry.name] = (st.st_size, st.st_mtime_ns)
    except OSError:
        return empty

    rows = {f.rel_path: f for f in db.query(RunFiles).filter(RunFiles.run_uuid == run.uuid,
                                                              RunFiles.rel_path.in_(list(current))).all()} if current else {}
    # A run past its upload whose files have no record was sent before files were recorded one by one.
    sent_without_record = getattr(run, "status", None) in ("verifying", "completed", "verify_failed")
    files = []
    for name in sorted(current):
        size, mtime_ns = current[name]
        f = rows.get(name)
        if f is None and sent_without_record:
            state = "sent"
        elif f is None or not f.uploaded:
            state = "waiting"
        elif not f.kept and (f.size, f.mtime_ns) != (size, mtime_ns):
            state = "changed"
        else:
            state = "sent"
        files.append({"name": name, "size": size, "state": state})

    states = {f["state"] for f in files}
    group  = "changed" if "changed" in states else "sent" if files and states == {"sent"} else "waiting" if files else None
    return {
        "accessible":  True,
        "state":       group,
        "count":       len(files),
        "sent_count":  sum(1 for f in files if f["state"] == "sent"),
        "total_bytes": sum(f["size"] for f in files),
        "files":       files,
    }


def list_top_level_dirs(run_folder: str, exclusions: list[str]) -> list[str]:
    """Top-level directory names of a run (includes empty ones), minus hidden/excluded names."""
    all_exclusions = BUILTIN_EXCLUSIONS + (exclusions or [])
    names = []
    for entry in os.scandir(run_folder):
        if entry.is_dir() and not _is_excluded(entry.name, all_exclusions):
            names.append(entry.name)
    return sorted(names)


def uploaded_files(run_uuid, db, directory: str | None = None) -> dict[str, tuple[int, int]]:
    """
    {rel_path: (size, mtime_ns)} of uploaded files for a run, optionally limited to one top-level directory.
    Kept files (the TRE version was kept on purpose) are left out: their local changes are no conflict.
    """
    from db.models.run_files import RunFiles
    q = db.query(RunFiles).filter(RunFiles.run_uuid == run_uuid, RunFiles.uploaded == True, RunFiles.kept == False)
    if directory is not None:
        q = q.filter(RunFiles.rel_path.startswith(f"{directory}/", autoescape=True))
    return {f.rel_path: (f.size, f.mtime_ns) for f in q.all()}


def kept_files(run_uuid, db, directory: str | None = None) -> dict[str, str]:
    """{rel_path: sha256} of files whose TRE version was kept: never sent again, listed with the sent digest."""
    from db.models.run_files import RunFiles
    q = db.query(RunFiles).filter(RunFiles.run_uuid == run_uuid, RunFiles.kept == True)
    if directory is not None:
        q = q.filter(RunFiles.rel_path.startswith(f"{directory}/", autoescape=True))
    return {f.rel_path: f.sha256 for f in q.all()}


def manifest_inputs(run_uuid, db) -> dict:
    """
    What the next manifest must take from run_files, as create_checksum_file keyword arguments:
      fixed_digests  kept files the TRE has not confirmed yet — listed with the digest that was sent
      skip_files     files the TRE confirmed (they left its inbox) — not listed again
      extra_digests  earlier copies of files sent again as a new revision — still in the inbox
    """
    from db.models.run_files import RunFiles
    fixed, skip, extra = {}, {}, []
    for f in db.query(RunFiles).filter(RunFiles.run_uuid == run_uuid).all():
        if f.confirmed:
            skip[f.rel_path] = None if f.kept else (f.size, f.mtime_ns)
            continue
        if f.kept:
            fixed[f.rel_path] = f.sha256
        if f.replaced_sha256:
            extra += [h for h in f.replaced_sha256.split() if h]
    return {"fixed_digests": fixed, "skip_files": skip, "extra_digests": extra}


def mark_confirmed(run_uuid, db) -> int:
    """The TRE confirmed the run: every sent file (and its earlier copies) has left the inbox."""
    from db.models.run_files import RunFiles
    rows = db.query(RunFiles).filter(RunFiles.run_uuid == run_uuid, RunFiles.uploaded == True).all()
    for f in rows:
        f.confirmed, f.replaced_sha256 = True, None
    db.commit()
    return len(rows)


def revisions(run_uuid, db) -> dict[str, int]:
    """{rel_path: revision} of files that are sent under a revision name (revision above 1)."""
    from db.models.run_files import RunFiles
    rows = db.query(RunFiles.rel_path, RunFiles.revision).filter(RunFiles.run_uuid == run_uuid, RunFiles.revision > 1).all()
    return {rel: rev for rel, rev in rows}


def known_digests(run_uuid, db) -> dict[str, tuple[int, int, str]]:
    """{rel_path: (size, mtime_ns, sha256)} of every hashed file of a run — used to skip re-hashing."""
    from db.models.run_files import RunFiles
    rows = db.query(RunFiles).filter(RunFiles.run_uuid == run_uuid).all()
    return {f.rel_path: (f.size, f.mtime_ns, f.sha256) for f in rows}


def mark_run_conflict(run, db, detail: str):
    """Move a run to transfer_conflict and record why in its status history."""
    from db.repositories.runs_status_history import add_run_status_history
    run.status = RUN_CONFLICT_STATUS
    db.commit()
    add_run_status_history(run_uuid=run.uuid, status=RUN_CONFLICT_STATUS, db=db, detail=detail)
    logger.warning(f"run '{run.name}' → {RUN_CONFLICT_STATUS}: {detail}")


def process_run(run, sequencer, db, publish, now: datetime | None = None) -> None:
    """
    One watcher pass over a single 'running' run of a directory_stability instrument.
    Updates run_directories and the run's activity fields, then publishes
    run_directory_upload_requested / run_completed as needed.
    """
    from db.models.run_directories import RunDirectories

    now          = now or datetime.now()
    st           = sequencer.type
    dir_minutes  = st.dir_stability_minutes or 10
    run_minutes  = st.run_stability_minutes or 60
    send_early   = sequencer.sent_to_tre == "auto"
    exclusions   = sequencer.exclusions or []
    run_folder   = os.path.join(sequencer.location, run.name)

    if not os.path.isdir(run_folder):
        logger.warning(f"directory stability: run folder not accessible: {run_folder}")
        return

    listing          = scan_tree(run_folder, exclusions)
    dir_listings, _  = split_top_level(listing)
    top_dirs         = list_top_level_dirs(run_folder, exclusions)
    rows             = {d.name: d for d in db.query(RunDirectories).filter(RunDirectories.run_uuid == run.uuid).all()}

    to_publish: list[str] = []
    conflicts:  list[str] = []

    for name in top_dirs:
        sub = dir_listings.get(name, {})
        fp  = fingerprint(sub)
        row = rows.get(name)

        if row is None:
            db.add(RunDirectories(run_uuid=run.uuid, name=name, state=WAITING, fingerprint=fp, stable_since=now,
                                  file_count=len(sub), total_bytes=sum(s for s, _ in sub.values())))
            logger.info(f"directory stability: tracking {run.name}/{name}")
            continue

        if row.state == CONFLICT:
            continue

        if fp != row.fingerprint:
            row.fingerprint  = fp
            row.stable_since = now
            row.file_count   = len(sub)
            row.total_bytes  = sum(s for s, _ in sub.values())
            if row.state in (SENT, FAILED):
                modified, deleted = diff_uploaded(sub, uploaded_files(run.uuid, db, name))
                if modified or deleted:
                    row.state  = CONFLICT
                    row.detail = conflict_detail(name, modified, deleted)
                    conflicts.append(row.detail)
                elif row.state == SENT:
                    # only new files — send them once the directory is quiet again
                    row.state = WAITING
                    logger.info(f"directory stability: new files in sent directory {run.name}/{name} — waiting again")
            continue

        quiet_for = now - (row.stable_since or now)
        if row.state == WAITING and send_early and quiet_for >= timedelta(minutes=dir_minutes):
            row.state = QUEUED
            to_publish.append(name)

    # a directory that was (partly) sent and then removed is a conflict too
    for name, row in rows.items():
        if name in top_dirs or row.state == CONFLICT:
            continue
        if uploaded_files(run.uuid, db, name):
            row.state  = CONFLICT
            row.detail = f"Directory '{name}' was removed after it was sent to the TRE."
            conflicts.append(row.detail)
        elif row.state in (WAITING, FAILED):
            db.delete(row)

    run_fp = fingerprint(listing)
    if run.activity_fingerprint != run_fp or run.last_change_at is None:
        run.activity_fingerprint = run_fp
        run.last_change_at       = now
    db.commit()

    if conflicts:
        mark_run_conflict(run, db, "\n\n".join(conflicts))
        return

    for name in to_publish:
        logger.info(f"directory stability: {run.name}/{name} quiet for {dir_minutes} min — queuing upload")
        publish("run_directory_upload_requested", run.name, sequencer.uuid, directory=name)

    busy = db.query(RunDirectories).filter(
        RunDirectories.run_uuid == run.uuid,
        RunDirectories.state.in_([QUEUED, UPLOADING]),
    ).count()
    if busy:
        return

    if now - run.last_change_at >= timedelta(minutes=run_minutes):
        logger.info(f"run completed (directory_stability): {run.name} quiet for {run_minutes} min")
        publish("run_completed", run.name, sequencer.uuid)
