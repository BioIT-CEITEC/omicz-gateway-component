import os
import sys
import json
import time
import threading
from uuid import UUID

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pika

import db.base  # registers all models so SQLAlchemy can resolve all relationships
from db.session import SESSION_LOCAL
from db.models.runs import Runs
from db.models.sequencers import Sequencers
from db.repositories.runs import create_run, update_run_status
from db.repositories.runs_status_history import add_run_status_history

from services.checksum import create_checksum_file, find_file_by_hash, _fmt_bytes, HashQueue, manifest_dir, find_manifest, remove_manifests
from services.tre import send_to_tre, check_verify_status, find_checksum_filename_in_s3, upload_file_list, UploadCancelled
from db.models.runs_status_history import RunsStatusHistory
from sqlalchemy import func
from services import dir_stability
from db.models.run_directories import RunDirectories
from db.models.run_files import RunFiles
from datetime import datetime
from db.repositories.settings import get_setting_int
from core.logger import get_logger

logger = get_logger("worker")

RABBITMQ_URL   = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
QUEUE_EVENTS   = "runs_events"    # run_created, run_completed  — fast, always processed immediately
QUEUE_PIPELINE = "runs_pipeline"  # upload, verify, directory uploads — slow, pipeline_parallel_runs at a time
QUEUE_CHECKSUM = "runs_checksum"  # checksum — slow, pipeline_parallel_checksums at a time, next to the uploads


def resolve_verify_detail(tre_error: str | None, run_folder: str, retries: int) -> str:
    """
    If tre_error looks like a SHA256 hash, find the matching filename in the run folder.
    Logs the result and returns a human-readable detail string.
    """
    if not tre_error:
        detail = f"checksum not found on S3 after {retries} retries"
        logger.warning(f"[verify] {detail}")
        return detail

    if len(tre_error.strip()) == 64 and all(c in "0123456789abcdefABCDEF" for c in tre_error.strip()):
        hash_value = tre_error.strip()
        logger.warning(f"[verify] TRE reported failed file — hash: {hash_value} — scanning run folder to resolve filename")
        filename = find_file_by_hash(run_folder, hash_value)
        if filename:
            detail = f"File failed verification: {filename} (sha256: {hash_value})"
            logger.warning(f"[verify] resolved: {detail}")
        else:
            detail = f"File failed verification — sha256: {hash_value} (file not found in run folder)"
            logger.warning(f"[verify] {detail}")
        return detail

    logger.warning(f"[verify] TRE error: {tre_error}")
    return tre_error


PROGRESS_MIN_INTERVAL = 2.0  # seconds between progress writes to the DB


def _throttled(write, min_interval: float = PROGRESS_MIN_INTERVAL):
    """
    Wrap a progress writer so it hits the DB at most once per min_interval.
    boto3 reports upload progress about 4× per MB (~4 million times per TB); writing
    each one to the DB under the upload lock slowed large transfers. The first and
    the final update (done == total) are always written.
    """
    last = [0.0]

    def callback(done: int, total: int, bytes_done: int, total_bytes: int):
        now = time.monotonic()
        final = total_bytes and bytes_done >= total_bytes or (total and done >= total)
        if not final and last[0] and now - last[0] < min_interval:
            return
        last[0] = now
        write(done, total, bytes_done, total_bytes)
    return callback


def _upload_text(done: int, total: int, bytes_done: int, total_bytes: int) -> str:
    """
    "12 / 170 files · 40.0 GB / 363.4 GB". s5cmd counts bytes as they are written to the network,
    and a file counts only once S3 has confirmed it, so every byte can be out while S3 is still
    storing the last files (or finishing a large multipart file); say so instead of showing "done".
    """
    text = f"{done} / {total} files · {_fmt_bytes(bytes_done)} / {_fmt_bytes(total_bytes)}"
    if total and done < total and bytes_done >= total_bytes:
        left = total - done
        text += f" · S3 finishing {left} file{'s' if left != 1 else ''}"
    return text


def _make_progress_callback(run_uuid, show_files: bool = False):
    """
    Returns a (throttled) callback that writes checksum / upload progress to the run's progress column.
    show_files adds the file count — s5cmd only reports whole files, so for a run of a few large
    files the byte count alone sits at 0 B for a long time.
    """
    @_throttled
    def callback(done: int, total: int, bytes_done: int, total_bytes: int):
        if show_files:
            text = _upload_text(done, total, bytes_done, total_bytes)
        else:
            text = f"{_fmt_bytes(bytes_done)} / {_fmt_bytes(total_bytes)}"
        db = SESSION_LOCAL()
        try:
            run = db.query(Runs).filter(Runs.uuid == run_uuid).first()
            if run:
                run.progress = text
                db.commit()
        except Exception as e:
            logger.warning(f"failed to update progress for run {run_uuid}: {e}")
        finally:
            db.close()
    return callback


def _make_stop_check(run_uuid, interval: float = 5.0):
    """
    Returns should_stop() for an upload: True once the run has left 'moving' (Cancel in the UI).
    Reads the DB at most every interval seconds; called from upload threads.
    """
    state = {"checked": 0.0, "stop": False}

    def should_stop() -> bool:
        now = time.monotonic()
        if not state["stop"] and now - state["checked"] >= interval:
            state["checked"] = now
            db = SESSION_LOCAL()
            try:
                run = db.query(Runs).filter(Runs.uuid == run_uuid).first()
                state["stop"] = run is None or run.status != "moving"
            except Exception as e:
                logger.warning(f"could not check status of run {run_uuid}: {e}")
            finally:
                db.close()
        return state["stop"]
    return should_stop


def resolve_checksum_filename(run_name: str, sequencer_uuid, db) -> str | None:
    """
    Read the checksum filename stored in DB after checksumming completed.
    Returns the filename (e.g. "abc123.CHECKSUM") or None.
    """
    from db.models.runs import Runs
    run = db.query(Runs).filter(Runs.name == run_name, Runs.sequencer_uuid == sequencer_uuid).first()
    if run and run.checksum_file:
        logger.info(f"[verify] checksum filename from DB: {run.checksum_file}")
        return run.checksum_file
    logger.warning(f"[verify] no checksum_file stored in DB for run '{run_name}'")
    return None


def get_sequencer(sequencer_uuid) -> Sequencers | None:
    """
    Fetches the full sequencer row from the DB.
    Used to read location, sent_to_tre, and delete_after_confirmation.
    """
    db = SESSION_LOCAL()
    try:
        sequencer = db.query(Sequencers).filter(Sequencers.uuid == sequencer_uuid).first()
        if sequencer:
            _ = sequencer.type  # load relationship while session is open
        return sequencer
    finally:
        db.close()


def _uses_directory_stability(sequencer) -> bool:
    return bool(sequencer.type and sequencer.type.completion_method == "directory_stability")


def record_digests(run_uuid, digests: dict[str, tuple[int, int, str]], db):
    """
    Store {rel_path: (size, mtime_ns, sha256)} from the checksum step in run_files.
    A file that is unchanged (same size, mtime and digest) keeps its 'uploaded' flag, so a
    retry does not send it again; anything else is recorded as not uploaded.
    """
    existing = {f.rel_path: f for f in db.query(RunFiles).filter(RunFiles.run_uuid == run_uuid).all()}
    for rel, (size, mtime_ns, sha) in digests.items():
        f = existing.get(rel)
        if f is not None and f.kept:
            continue   # the TRE copy was kept on purpose — its sent digest stays
        if f is None:
            db.add(RunFiles(run_uuid=run_uuid, rel_path=rel, size=size, mtime_ns=mtime_ns, sha256=sha, uploaded=False))
        elif (f.size, f.mtime_ns, f.sha256) != (size, mtime_ns, sha):
            f.size, f.mtime_ns, f.sha256, f.uploaded = size, mtime_ns, sha, False
    db.commit()


def mark_uploaded(run_uuid, rel_path: str, db):
    """Flag one file as uploaded (it was hashed in the checksum step). Unknown paths (the .CHECKSUM) are ignored."""
    f = db.query(RunFiles).filter(RunFiles.run_uuid == run_uuid, RunFiles.rel_path == rel_path).first()
    if f is not None and not f.uploaded:
        f.uploaded = True
        db.commit()


class DirectoryConflict(Exception):
    pass


class _DirProgress:
    """
    Progress of a directory whose files are hashed and uploaded at the same time, written to its
    progress column at most once per PROGRESS_MIN_INTERVAL (always when the upload finishes):
      "hashed 120.0 GB / 363.4 GB · sent 12 / 170 files · 40.0 GB / 363.4 GB" — the hashed part goes once it is done.
    The run page draws a bar for each part.
    hashed(n) is called from the hashing threads, upload(...) is upload_file_list's on_progress.
    """

    def __init__(self, dir_uuid, total_files: int, total_bytes: int):
        self.dir_uuid    = dir_uuid
        self.total_bytes = total_bytes
        self.hashed_     = 0
        self.sent        = (0, total_files, 0, total_bytes)
        self.lock        = threading.Lock()
        self.last        = 0.0

    def hashed(self, n: int):
        with self.lock:
            self.hashed_ += n
        self._write()

    def upload(self, done: int, total: int, bytes_done: int, total_bytes: int):
        with self.lock:
            self.sent = (done, total, bytes_done, total_bytes)
        self._write(force=total and done >= total)

    def _write(self, force: bool = False):
        with self.lock:
            now = time.monotonic()
            if not force and self.last and now - self.last < PROGRESS_MIN_INTERVAL:
                return
            self.last = now
            done, total, bytes_done, total_bytes = self.sent
            text = "sent " + _upload_text(done, total, bytes_done, total_bytes)
            if self.hashed_ < self.total_bytes:
                text = f"hashed {_fmt_bytes(self.hashed_)} / {_fmt_bytes(self.total_bytes)} · {text}"
        db = SESSION_LOCAL()
        try:
            row = db.query(RunDirectories).filter(RunDirectories.uuid == self.dir_uuid).first()
            if row:
                row.progress = text
                db.commit()
        except Exception as e:
            logger.warning(f"failed to update progress for directory {self.dir_uuid}: {e}")
        finally:
            db.close()


def handle_run_directory_upload_requested(name: str, sequencer_uuid, directory: str):
    """
    Directory stability: one top-level directory of a still-running run has been quiet
    for dir_stability_minutes. Hash and upload the files in it that were not sent yet.
    No .CHECKSUM is uploaded here — the TRE trigger is only sent at finalization.
      queued → uploading → sent
                         → failed    (upload error — Retry, or finalization picks the files up)
                         → conflict  (an already-sent file changed — run goes to transfer_conflict)
    """
    logger.info(f"run_directory_upload_requested → name={name} directory={directory} sequencer_uuid={sequencer_uuid}")
    db = SESSION_LOCAL()
    try:
        sequencer = get_sequencer(sequencer_uuid)
        run = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
        row = run and db.query(RunDirectories).filter(RunDirectories.run_uuid == run.uuid, RunDirectories.name == directory).first()
        if not sequencer or not run or not row or run.is_deleted or run.status != "running" or row.state != dir_stability.QUEUED:
            logger.warning(f"run_directory_upload_requested ignored for '{name}/{directory}' — "
                           f"run_status={run.status if run else None} dir_state={row.state if row else None}")
            return

        row.state    = dir_stability.UPLOADING
        row.detail   = None
        row.progress = "scanning files…"
        db.commit()

        run_folder = os.path.join(sequencer.location, name)
        dir_path   = os.path.join(run_folder, directory)
        current    = dir_stability.scan_tree(dir_path, sequencer.exclusions or [], prefix=directory)
        uploaded   = dir_stability.uploaded_files(run.uuid, db, directory)

        modified, deleted = dir_stability.diff_uploaded(current, uploaded)
        if modified or deleted:
            raise DirectoryConflict(dir_stability.conflict_detail(directory, modified, deleted))

        kept    = dir_stability.kept_files(run.uuid, db, directory)
        revs    = dir_stability.revisions(run.uuid, db)
        pending = sorted(rel for rel in current if rel not in uploaded and rel not in kept)
        logger.info(f"[dir upload] {name}/{directory}: {len(pending)} file(s) to send, {len(uploaded)} already sent")

        # each file is hashed before it is sent, and the upload starts on it right away, so the network
        # does not wait for the whole directory; the digest is only trusted if the file is unchanged after the upload
        paths    = [os.path.join(run_folder, rel) for rel in pending]
        progress = _DirProgress(row.uuid, len(pending), sum(current[rel][0] for rel in pending))
        hasher   = HashQueue(paths, on_bytes=progress.hashed)

        def _record(local_path, relative_path):
            rel = os.path.relpath(local_path, run_folder).replace(os.sep, "/")
            size, mtime_ns = current[rel]
            digest = hasher.wait(local_path)     # known: the file was only sent after it was hashed
            st = os.stat(local_path)
            if (st.st_size, st.st_mtime_ns) != (size, mtime_ns):
                raise DirectoryConflict(dir_stability.conflict_detail(directory, [rel], []))
            f = db.query(RunFiles).filter(RunFiles.run_uuid == run.uuid, RunFiles.rel_path == rel).first()
            if f is None:
                f = RunFiles(run_uuid=run.uuid, rel_path=rel)
                db.add(f)
            f.size, f.mtime_ns, f.sha256, f.uploaded = size, mtime_ns, digest, True
            db.commit()

        try:
            if pending:
                upload_file_list(
                    [(p, os.path.join(name, dir_stability.revision_path(rel, revs.get(rel, 1)))) for p, rel in zip(paths, pending)],
                    sequencer.slug,
                    on_progress=progress.upload,
                    on_file_done=_record,
                    ready=hasher.wait,
                )
        finally:
            hasher.abort()   # an upload that failed leaves nothing hashing in the background

        db.refresh(row)
        row.state    = dir_stability.SENT
        row.sent_at  = datetime.now()
        row.progress = None
        db.commit()
        logger.info(f"[dir upload] {name}/{directory} sent")

    except DirectoryConflict as e:
        logger.warning(f"[dir upload] conflict in '{name}/{directory}': {e}")
        db.rollback()
        row.state, row.detail, row.progress = dir_stability.CONFLICT, str(e), None
        db.commit()
        if run.status == "running":
            dir_stability.mark_run_conflict(run, db, str(e))
    except Exception as e:
        logger.error(f"[dir upload] FAILED for '{name}/{directory}': {e}", exc_info=True)
        try:
            db.rollback()
            row.state, row.detail, row.progress = dir_stability.FAILED, str(e), None
            db.commit()
        except Exception:
            pass
    finally:
        db.close()


def handle_run_created(name: str, sequencer_uuid: str):
    """
    A new run folder was detected by the watcher.
    Insert it into the DB with status = "running".
    """
    logger.info(f"run_created → name={name} sequencer_uuid={sequencer_uuid}")
    db = SESSION_LOCAL()
    try:
        # Guard: PollingObserver fires on_created for ALL existing folders on startup,
        # so this event can arrive for a run that is already in the DB (e.g. after
        # watcher restart). Skip silently to avoid duplicate rows.
        existing = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
        if existing:
            logger.warning(f"run_created ignored for '{name}' — already in DB (status={existing.status})")
            return

        run = create_run(name=name, sequencer_uuid=sequencer_uuid, db=db)
        add_run_status_history(run_uuid=run.uuid, status="running", db=db)
        logger.info(f"saved run '{name}' to DB")
    except Exception as e:
        logger.error(f"failed to save run '{name}': {e}", exc_info=True)
    finally:
        db.close()


def _changed_after_sent(run, sequencer, db):
    """(modified, deleted) among the files already sent for this run, or None when nothing changed."""
    run_folder = os.path.join(sequencer.location, run.name)
    if not os.path.isdir(run_folder):
        return None
    sent = dir_stability.uploaded_files(run.uuid, db)
    if not sent:
        return None
    current = dir_stability.scan_tree(run_folder, sequencer.exclusions or [])
    modified, deleted = dir_stability.diff_uploaded(current, sent)
    return (modified, deleted) if modified or deleted else None


def handle_run_completed(name: str, sequencer_uuid):
    """
    Completion signal detected by the watcher.
    Sets status to running_finished, then checks the sequencer's
    sent_to_tre setting:
      - auto   → publish run_checksum_requested; it goes to the checksum queue, so the
                 run is hashed even while other runs upload
      - manual → stop here; a button in the UI will trigger the next step
    """
    logger.info(f"run_completed → name={name} sequencer_uuid={sequencer_uuid}")
    db = SESSION_LOCAL()
    try:
        # guard: skip if the run has already moved past running_finished
        existing = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
        if existing and (existing.is_deleted or existing.status != "running"):
            logger.warning(f"run_completed ignored for '{name}' — is_deleted={existing.is_deleted} status='{existing.status}'")
            return

        run = update_run_status(name=name, sequencer_uuid=sequencer_uuid, new_status="running_finished", db=db)
        add_run_status_history(run_uuid=run.uuid, status="running_finished", db=db)
        logger.info(f"status updated to 'running_finished' for run '{name}'")

        sequencer = get_sequencer(sequencer_uuid)
        if not sequencer:
            logger.error(f"sequencer {sequencer_uuid} not found — cannot determine sent_to_tre setting")
            return

        # A file that was sent and then changed can never be corrected on the TRE (no overwrites), and a
        # manifest with its new hash would fail verification. Stop here and let a person decide.
        changed = _changed_after_sent(run, sequencer, db)
        if changed:
            dir_stability.mark_run_conflict(run, db, dir_stability.run_conflict_detail(*changed))
            return

        if sequencer.sent_to_tre == "auto":
            logger.info(f"sent_to_tre=auto — publishing run_checksum_requested for '{name}'")
            from services.publisher import publish
            publish("run_checksum_requested", name, sequencer_uuid)
        else:
            logger.info(f"sent_to_tre=manual — waiting for user to trigger upload for '{name}'")

    except Exception as e:
        logger.error(f"failed to handle run_completed for '{name}': {e}", exc_info=True)
    finally:
        db.close()


def handle_run_checksum_requested(name: str, sequencer_uuid):
    """
    Triggered after running_finished (auto) or by the "Send to TRE" button (manual).
    1. Set status to checksumming
    2. Write the <hash>.CHECKSUM manifest (SHA256 per file) to manifest_dir — CHECKSUM_DIR or the run folder
    3. Publish run_upload_requested so the worker continues to S3 upload
    """
    logger.info(f"run_checksum_requested → name={name} sequencer_uuid={sequencer_uuid}")
    db = SESSION_LOCAL()
    try:
        sequencer = get_sequencer(sequencer_uuid)
        if not sequencer:
            logger.error(f"sequencer {sequencer_uuid} not found — cannot checksum run '{name}'")
            return

        # Guard: skip if run is already actively processing or done.
        # NOTE: do NOT include "queued" here — the start-upload API sets status=queued
        # BEFORE publishing run_checksum_requested, so the worker would discard the
        # legitimate first event if queued were in this list.
        # - move_failed: cancelled by user
        # - checksumming / moving / verifying: already in flight (stale duplicate event)
        # - completed: already done
        existing = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
        stale_queued = existing and existing.status == "queued" and bool(existing.checksum_file)
        if existing and (existing.is_deleted or stale_queued or existing.status in ("move_failed", "verify_failed", "checksumming", "moving", "verifying", "completed")):
            logger.warning(f"run_checksum_requested ignored for '{name}' — is_deleted={existing.is_deleted} status='{existing.status}' stale_queued={stale_queued}")
            return

        # If checksum_file was cleared in DB (user triggered a fresh retry via the API),
        # delete any stale .CHECKSUM file on disk so create_checksum_file re-generates it.
        # This prevents reusing an old checksum after the run folder contents have changed.
        if existing and not existing.checksum_file:
            remove_manifests(sequencer.location, sequencer.slug, name)

        run = update_run_status(name=name, sequencer_uuid=sequencer_uuid, new_status="checksumming", db=db)
        add_run_status_history(run_uuid=run.uuid, status="checksumming", db=db)
        logger.info(f"status updated to 'checksumming' for run '{name}'")

        # reuse digests of files hashed before (sent early by directory stability, or an earlier
        # attempt of this run) when size and mtime are unchanged — no re-hashing of terabytes on retry
        known   = dir_stability.known_digests(run.uuid, db)
        digests = {}
        checksum_path = create_checksum_file(run_name=name, sequencer_location=sequencer.location, exclusions=sequencer.exclusions or [], on_progress=_make_progress_callback(run.uuid), known_digests=known,
                                             on_digest=lambda rel, size, mtime_ns, sha: digests.__setitem__(rel, (size, mtime_ns, sha)),
                                             out_dir=manifest_dir(sequencer.location, sequencer.slug, name),
                                             **dir_stability.manifest_inputs(run.uuid, db))
        record_digests(run.uuid, digests, db)

        # checksumming done — store filename in DB, set queued, clear progress
        run_obj = db.query(Runs).filter(Runs.uuid == run.uuid).first()
        if run_obj:
            run_obj.status        = "queued"
            run_obj.progress      = None
            run_obj.checksum_file = os.path.basename(checksum_path)
            db.commit()
            logger.info(f"stored checksum_file='{run_obj.checksum_file}' for run '{name}'")
        add_run_status_history(run_uuid=run.uuid, status="queued", db=db)

        _continue_after_checksum(name, sequencer_uuid, run.uuid, os.path.join(sequencer.location, name),
                                 sequencer.exclusions or [], checksum_path, db)

    except Exception as e:
        logger.error(f"failed during checksum for run '{name}': {e}", exc_info=True)
        try:
            run = update_run_status(name=name, sequencer_uuid=sequencer_uuid, new_status="move_failed", db=db)
            add_run_status_history(run_uuid=run.uuid, status="move_failed", db=db, detail=str(e))
        except Exception:
            pass
    finally:
        db.close()


def _bytes_left_to_send(run_uuid, run_folder: str, exclusions: list[str], checksum_path: str, db) -> int:
    """
    Bytes a run still has to upload after its checksum: files not sent yet (or changed since),
    plus the .CHECKSUM. Scans the folder instead of using the checksum step's digests, because
    a retry reuses an existing .CHECKSUM and reports no files.
    """
    sent    = dir_stability.uploaded_files(run_uuid, db)
    kept    = dir_stability.kept_files(run_uuid, db)
    current = dir_stability.scan_tree(run_folder, exclusions)
    left    = sum(size for rel, (size, mtime_ns) in current.items() if rel not in kept and sent.get(rel) != (size, mtime_ns))
    return left + os.path.getsize(checksum_path)


def _continue_after_checksum(name: str, sequencer_uuid, run_uuid, run_folder: str, exclusions: list[str], checksum_path: str, db):
    """
    Hand a checksummed run to its upload. When little is left to send (directory stability sent
    the folders already, so only root files and the .CHECKSUM remain), upload it here at once —
    it does not need to wait hours for an upload slot behind another run's terabytes, and takes
    the shared link for seconds. This holds the checksum slot while it uploads, which is why the
    limit is small. Otherwise queue it for an upload slot.
    """
    limit = get_setting_int("upload_fast_lane_mb", 256) * 1024 * 1024
    left  = _bytes_left_to_send(run_uuid, run_folder, exclusions, checksum_path, db)
    if limit and left <= limit:
        logger.info(f"'{name}': {_fmt_bytes(left)} left to send (limit {_fmt_bytes(limit)}) — uploading now, without waiting for an upload slot")
        handle_run_upload_requested(name, sequencer_uuid)
        return
    _publish_after_job("run_upload_requested", name, sequencer_uuid)
    logger.info(f"checksum done — {_fmt_bytes(left)} left to send, run_upload_requested for '{name}'")


def handle_run_upload_requested(name: str, sequencer_uuid):
    """
    Triggered either automatically (sent_to_tre=auto) or by a manual button click.
    Uploads the run folder directly to S3 — no zipping.
    1. Set status to moving  → upload → on error: move_failed
    2. Set status to verifying → poll S3 for TRE confirmation → on error: verify_failed
    3. Set status to completed
    """
    logger.info(f"run_upload_requested → name={name} sequencer_uuid={sequencer_uuid}")
    db = SESSION_LOCAL()

    sequencer = get_sequencer(sequencer_uuid)
    if not sequencer:
        logger.error(f"sequencer {sequencer_uuid} not found — cannot upload run '{name}'")
        db.close()
        return

    # Guard: skip if run was cancelled, deleted, or a verify-only retry is already in progress
    existing = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
    if existing and (existing.is_deleted or existing.status in ("move_failed", "verify_failed", "verifying", "completed")):
        logger.warning(f"run_upload_requested ignored for '{name}' — is_deleted={existing.is_deleted} status='{existing.status}'")
        db.close()
        return

    # ── step 1: upload ────────────────────────────────────────────────────────
    try:
        run = update_run_status(name=name, sequencer_uuid=sequencer_uuid, new_status="moving", db=db)
        run.progress = "scanning files…"
        db.commit()
        add_run_status_history(run_uuid=run.uuid, status="moving", db=db)
        logger.info(f"status updated to 'moving' for run '{name}'")

        # resume: files already sent (earlier attempt, or directory stability) are skipped when unchanged
        already    = dir_stability.uploaded_files(run.uuid, db)
        run_folder = os.path.join(sequencer.location, name)
        if already:
            logger.info(f"[upload] '{name}': {len(already)} file(s) already sent — skipped if unchanged")
        manifest = find_manifest(sequencer.location, sequencer.slug, name, run.checksum_file) if run.checksum_file else None
        if not manifest:
            raise RuntimeError(f"Checksum file '{run.checksum_file}' not found — use Retry to create it again")
        send_to_tre(run_name=name, sequencer_location=sequencer.location, sequencer_slug=sequencer.slug, exclusions=sequencer.exclusions or [], on_progress=_make_progress_callback(run.uuid, show_files=True), already_uploaded=already,
                    on_file_done=lambda local_path, _rel: mark_uploaded(run.uuid, os.path.relpath(local_path, run_folder).replace(os.sep, "/"), db),
                    should_stop=_make_stop_check(run.uuid), manifest_path=manifest,
                    revisions=dir_stability.revisions(run.uuid, db), skip=set(dir_stability.kept_files(run.uuid, db)))
        logger.info(f"run folder uploaded to S3 for run '{name}'")

    except UploadCancelled:
        # Cancel set the status already; finished files are recorded, so Retry resumes from there
        logger.info(f"[upload] stopped for run '{name}' — cancelled")
        db.close()
        return

    except Exception as e:
        logger.error(f"[upload] FAILED for run '{name}': {e}", exc_info=True)
        try:
            # Only set move_failed if still in 'moving' — a retry click may have already
            # changed the status to 'queued', in which case we must not overwrite it.
            current = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
            if current and current.status == "moving":
                run = update_run_status(name=name, sequencer_uuid=sequencer_uuid, new_status="move_failed", db=db)
                add_run_status_history(run_uuid=run.uuid, status="move_failed", db=db, detail=str(e))
            else:
                logger.info(f"[upload] not setting move_failed — status is already '{current.status if current else 'unknown'}' (retry in progress?)")
        except Exception:
            pass
        db.close()
        return

    # ── step 2: hand over to the verifier ─────────────────────────────────────
    # The TRE takes minutes to confirm. Waiting here would hold the single pipeline
    # slot, so the next run could not upload. The verifier thread picks the run up.
    try:
        current = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
        db.refresh(current)
        if current.status != "moving":
            # cancelled right as the last file finished — leave the status the user set
            logger.info(f"[upload] not setting verifying — status is already '{current.status}'")
            return
        run = update_run_status(name=name, sequencer_uuid=sequencer_uuid, new_status="verifying", db=db)
        run.progress = None
        db.commit()
        add_run_status_history(run_uuid=run.uuid, status="verifying", db=db)
        logger.info(f"status updated to 'verifying' for run '{name}' — verifier will poll the TRE")
    except Exception as e:
        logger.error(f"failed to set '{name}' to verifying: {e}", exc_info=True)
    finally:
        db.close()


def handle_run_rechecksum_requested(name: str, sequencer_uuid):
    """
    Triggered when the user wants to force a fresh checksum after verify_failed.
    Deletes the existing .CHECKSUM file(s) first, then runs the full
    checksum → upload → verify pipeline from scratch.
    """
    logger.info(f"run_rechecksum_requested → name={name} sequencer_uuid={sequencer_uuid}")
    db = SESSION_LOCAL()
    try:
        sequencer = get_sequencer(sequencer_uuid)
        if not sequencer:
            logger.error(f"sequencer {sequencer_uuid} not found — cannot rechecksum run '{name}'")
            return

        existing = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
        if existing and existing.is_deleted:
            logger.warning(f"run_rechecksum_requested ignored for '{name}' — run is deleted")
            return

        run_folder = os.path.join(sequencer.location, name)
        remove_manifests(sequencer.location, sequencer.slug, name)

        run = update_run_status(name=name, sequencer_uuid=sequencer_uuid, new_status="checksumming", db=db)
        add_run_status_history(run_uuid=run.uuid, status="checksumming", db=db)
        logger.info(f"status updated to 'checksumming' for run '{name}'")

        # forced fresh checksum: hash everything again, but record the result so the upload can resume
        digests = {}
        checksum_path = create_checksum_file(run_name=name, sequencer_location=sequencer.location, exclusions=sequencer.exclusions or [], on_progress=_make_progress_callback(run.uuid),
                                             on_digest=lambda rel, size, mtime_ns, sha: digests.__setitem__(rel, (size, mtime_ns, sha)),
                                             out_dir=manifest_dir(sequencer.location, sequencer.slug, name),
                                             **dir_stability.manifest_inputs(run.uuid, db))
        record_digests(run.uuid, digests, db)

        # checksumming done — store filename in DB, set queued, clear progress
        run_obj = db.query(Runs).filter(Runs.uuid == run.uuid).first()
        if run_obj:
            run_obj.status        = "queued"
            run_obj.progress      = None
            run_obj.checksum_file = os.path.basename(checksum_path)
            db.commit()
            logger.info(f"stored checksum_file='{run_obj.checksum_file}' for run '{name}'")
        add_run_status_history(run_uuid=run.uuid, status="queued", db=db)

        _continue_after_checksum(name, sequencer_uuid, run.uuid, run_folder, sequencer.exclusions or [], checksum_path, db)

    except Exception as e:
        logger.error(f"failed during rechecksum for run '{name}': {e}", exc_info=True)
        try:
            run = update_run_status(name=name, sequencer_uuid=sequencer_uuid, new_status="move_failed", db=db)
            add_run_status_history(run_uuid=run.uuid, status="move_failed", db=db, detail=str(e))
        except Exception:
            pass
    finally:
        db.close()


def handle_run_verify_requested(name: str, sequencer_uuid):
    """
    Retry verification only. Verification itself runs in the verifier thread,
    so this just (re)starts the wait by setting the run to 'verifying'.
    Kept for messages published before the verifier existed.
    """
    logger.info(f"run_verify_requested → name={name} sequencer_uuid={sequencer_uuid}")
    db = SESSION_LOCAL()
    try:
        run = db.query(Runs).filter(Runs.name == name, Runs.sequencer_uuid == sequencer_uuid).first()
        if not run or run.is_deleted or run.status in ("verifying", "completed"):
            logger.info(f"run_verify_requested: nothing to do for '{name}' (status={run.status if run else None})")
            return
        run.status   = "verifying"
        run.progress = None
        db.commit()
        add_run_status_history(run_uuid=run.uuid, status="verifying", db=db)
    finally:
        db.close()


# ── TRE verifier ──────────────────────────────────────────────────────────────

def _verifying_since(run, db) -> datetime:
    """When the current verification wait started (latest 'verifying' history entry)."""
    since = (
        db.query(func.max(RunsStatusHistory.created_at))
        .filter(RunsStatusHistory.run_uuid == run.uuid, RunsStatusHistory.status == "verifying")
        .scalar()
    )
    return since or run.updated_at or datetime.now()


def _finish_verification(run, db, new_status: str, detail: str | None = None):
    """Set completed / verify_failed — only if the run is still verifying (a retry or cancel may have changed it)."""
    db.refresh(run)
    if run.status != "verifying":
        return
    run.status = new_status
    db.commit()
    if new_status == "completed":
        # the TRE moved everything it checked out of its inbox — a later manifest must not list it
        dir_stability.mark_confirmed(run.uuid, db)
    add_run_status_history(run_uuid=run.uuid, status=new_status, db=db, detail=detail)
    log = logger.info if new_status == "completed" else logger.warning
    log(f"[verifier] '{run.name}' → {new_status}" + (f": {detail}" if detail else ""))


def check_verifying_run(run, db, now: datetime | None = None):
    """
    One single-shot TRE check for one run in 'verifying':
      empty confirmation file   → completed
      file with content         → verify_failed (TRE reported a problem)
      not there yet / S3 error  → keep waiting until the deadline:
                                  verify_retries × verify_interval, plus verify_minutes_per_100gb
                                  per 100 GB of run data (1 h + 24 min/100 GB by default: 1 TB → 5 h)
    """
    now      = now or datetime.now()
    retries  = get_setting_int("verify_retries", 60)
    interval = get_setting_int("verify_interval", 60)
    # the TRE re-hashes every byte before it confirms — large runs get extra time
    per_100gb = get_setting_int("verify_minutes_per_100gb", 24)
    # SUM(bigint) comes back from Postgres as Decimal
    run_bytes = int(db.query(func.coalesce(func.sum(RunFiles.size), 0)).filter(RunFiles.run_uuid == run.uuid).scalar() or 0)
    deadline  = retries * interval + int(run_bytes / 100e9 * per_100gb * 60)   # proportional to size

    if not run.checksum_file:
        _finish_verification(run, db, "verify_failed", "checksum filename not found in DB — re-upload required")
        return

    result = check_verify_status(run.checksum_file)
    status = result.get("status")

    if status == "success":
        _finish_verification(run, db, "completed")
    elif status == "failed":
        sequencer  = get_sequencer(run.sequencer_uuid)
        run_folder = os.path.join(sequencer.location, run.name) if sequencer else ""
        _finish_verification(run, db, "verify_failed", resolve_verify_detail(result.get("detail"), run_folder, retries))
    else:
        waited = (now - _verifying_since(run, db)).total_seconds()
        if status == "error":
            logger.warning(f"[verifier] S3 error for '{run.name}': {result.get('detail')}")
        if waited >= deadline:
            minutes = round(deadline / 60)
            _finish_verification(run, db, "verify_failed",
                                 f"TRE confirmation not received within {minutes} min ({retries} checks). "
                                 f"The TRE may still be processing — use Retry Verification later.")
        else:
            logger.debug(f"[verifier] '{run.name}' pending ({waited:.0f}s / {deadline}s)")


def check_verifying_runs():
    """One pass over every run waiting for TRE confirmation."""
    db = SESSION_LOCAL()
    try:
        runs = db.query(Runs).filter(Runs.status == "verifying", Runs.is_deleted == False).all()
        for run in runs:
            try:
                check_verifying_run(run, db)
            except Exception as e:
                db.rollback()
                logger.error(f"[verifier] error checking '{run.name}': {e}", exc_info=True)
    finally:
        db.close()


def _verifier_loop():
    logger.info("verifier started — polling TRE confirmations for runs in 'verifying'")
    while True:
        try:
            check_verifying_runs()
        except Exception as e:
            logger.error(f"[verifier] pass failed: {e}", exc_info=True)
        time.sleep(get_setting_int("verify_interval", 60))


def dispatch(body: bytes):
    """Parse one message and run its handler. Errors are logged, never raised."""
    try:
        message = json.loads(body)
        event          = message.get("event")
        name           = message.get("name")
        sequencer_uuid = UUID(message.get("sequencer_uuid"))

        if event == "run_created":
            handle_run_created(name=name, sequencer_uuid=sequencer_uuid)

        elif event == "run_completed":
            handle_run_completed(name=name, sequencer_uuid=sequencer_uuid)

        elif event == "run_checksum_requested":
            handle_run_checksum_requested(name=name, sequencer_uuid=sequencer_uuid)

        elif event == "run_upload_requested":
            handle_run_upload_requested(name=name, sequencer_uuid=sequencer_uuid)

        elif event == "run_verify_requested":
            handle_run_verify_requested(name=name, sequencer_uuid=sequencer_uuid)

        elif event == "run_rechecksum_requested":
            handle_run_rechecksum_requested(name=name, sequencer_uuid=sequencer_uuid)

        elif event == "run_directory_upload_requested":
            handle_run_directory_upload_requested(name=name, sequencer_uuid=sequencer_uuid, directory=message.get("directory"))

        else:
            logger.warning(f"unknown event: {event}")

    except Exception as e:
        logger.error(f"failed to process message: {e}", exc_info=True)


def on_message(channel, method, properties, body):
    """
    Events queue: handlers are fast DB operations, so run them inline and ack.
    ack tells RabbitMQ "I processed this message, remove it from the queue";
    without ack, RabbitMQ keeps the message and re-delivers it if the worker restarts.
    """
    try:
        dispatch(body)
    finally:
        channel.basic_ack(delivery_tag=method.delivery_tag)


BUSY_RUN_REQUEUE_DELAY = 30        # seconds a job of a busy run waits before it goes back to the queue
PARALLEL_RUNS_CHECK_INTERVAL = 15  # seconds between reads of pipeline_parallel_runs / pipeline_parallel_checksums

_busy_runs: set[tuple] = set()
_busy_runs_lock = threading.Lock()
_job = threading.local()   # .after: messages a running pipeline job sends once it has released its run


def _publish_after_job(event: str, name: str, sequencer_uuid, **extra):
    """
    Publish the next step of a run. Inside a pipeline job it is sent only after the job has
    released the run: sent earlier, the other consumer would find the run still busy and push
    the next step to the back of its queue for BUSY_RUN_REQUEUE_DELAY.
    """
    from services.publisher import publish
    after = getattr(_job, "after", None)
    if after is None:
        publish(event, name, sequencer_uuid, **extra)
    else:
        after.append((event, name, sequencer_uuid, extra))


def _claim_run(key: tuple) -> bool:
    """Mark a run as busy; False if another pipeline job of the same run is running."""
    with _busy_runs_lock:
        if key in _busy_runs:
            return False
        _busy_runs.add(key)
        return True


def _release_run(key: tuple):
    with _busy_runs_lock:
        _busy_runs.discard(key)


def _run_key(body: bytes) -> tuple:
    try:
        message = json.loads(body)
        return (message.get("name"), message.get("sequencer_uuid"))
    except Exception:
        return (None, None)


def _requeue(body: bytes):
    """Send a message to the back of its queue, so jobs of other runs go first."""
    from services.publisher import publish
    message = json.loads(body)
    publish(message.pop("event"), message.pop("name"), message.pop("sequencer_uuid"), **message)


def _apply_limit(channel, setting: str):
    """
    Set a pipeline channel's prefetch_count from a setting (pipeline_parallel_runs or
    pipeline_parallel_checksums); called on the connection thread. global_qos=True makes it a
    limit for the whole channel, which RabbitMQ applies at once and which counts every
    unacknowledged task on the channel. (A per-consumer limit only takes effect for consumers
    created after the change.)
    """
    wanted = max(1, get_setting_int(setting, 1))
    if getattr(channel, "_omicz_prefetch", None) == wanted:
        return
    channel.basic_qos(prefetch_count=wanted, global_qos=True)
    channel._omicz_prefetch = wanted
    logger.info(f"{setting} = {wanted}: up to {wanted} task(s) at the same time")


def _watch_limit(connection, channel, setting: str):
    """
    Apply the setting now and again every PARALLEL_RUNS_CHECK_INTERVAL. Re-reading it only when
    a message arrives would not work: while every slot is busy nothing is delivered, so raising
    1 → 2 during a long upload would wait for that upload to end.
    """
    try:
        _apply_limit(channel, setting)
    except Exception as e:
        logger.error(f"could not apply {setting}: {e}")
    connection.call_later(PARALLEL_RUNS_CHECK_INTERVAL, lambda: _watch_limit(connection, channel, setting))


def on_pipeline_message(channel, method, properties, body):
    """
    Pipeline queue: checksum / upload / verify can take hours. Running them inside
    this callback would block pika's I/O loop, so no heartbeats are sent, RabbitMQ
    closes the connection after ~3 min ("missed heartbeats from client"), the ack
    fails, the worker crashes and the message is redelivered.

    Instead the task runs in its own thread while start_consuming() keeps the
    connection alive. The ack is handed back to the connection thread with
    add_callback_threadsafe (pika channels are not thread-safe). prefetch_count is
    pipeline_parallel_runs (pipeline queue) or pipeline_parallel_checksums (checksum
    queue), so that many tasks run at the same time; RabbitMQ delivers the next
    message only after an ack frees a slot.

    Used for both the pipeline and the checksum queue. Two jobs of the same run never
    run together, whichever queue they come from (e.g. its final checksum while one of
    its directories is still uploading): such a job waits BUSY_RUN_REQUEUE_DELAY and
    goes to the back of its queue, so its slot is free for other runs.
    """
    connection = channel.connection
    delivery_tag = method.delivery_tag
    key = _run_key(body)

    def _ack():
        if channel.is_open:
            channel.basic_ack(delivery_tag=delivery_tag)
        else:
            logger.warning(f"channel closed before ack (delivery_tag={delivery_tag}) — message will be redelivered")

    def _nack():
        # the copy could not be published: hand the message back to RabbitMQ instead of dropping it
        if channel.is_open:
            channel.basic_nack(delivery_tag=delivery_tag, requeue=True)

    def _run():
        done = _ack
        try:
            if _claim_run(key):
                _job.after = []
                try:
                    dispatch(body)
                finally:
                    _release_run(key)
                    after, _job.after = _job.after, None
                    from services.publisher import publish
                    for event, name, seq, extra in after:
                        publish(event, name, seq, **extra)
            else:
                logger.info(f"run '{key[0]}' is busy with another job — re-queuing in {BUSY_RUN_REQUEUE_DELAY}s")
                time.sleep(BUSY_RUN_REQUEUE_DELAY)
                try:
                    _requeue(body)
                except Exception as e:
                    logger.error(f"could not re-queue job of run '{key[0]}': {e}")
                    done = _nack
        except Exception as e:
            logger.error(f"pipeline task crashed: {e}", exc_info=True)
        finally:
            try:
                connection.add_callback_threadsafe(done)
            except Exception as e:
                logger.error(f"could not schedule ack (delivery_tag={delivery_tag}): {e}")

    threading.Thread(target=_run, daemon=True, name="pipeline-task").start()


def recover_stuck_runs():
    """
    On worker startup, find any runs stuck in intermediate states
    (checksumming / moving) and move them to the appropriate
    failed status so the retry button picks up from the right stage:
      checksumming → failed       (retry re-checksums and re-uploads)
      moving       → move_failed  (retry re-uploads only)
    Runs in 'verifying' are left alone — the verifier thread resumes them.
    """
    RECOVERY_MAP = {
        "checksumming": ("failed",       "Worker restarted during checksumming — use Retry to resume"),
        "moving":       ("move_failed",  "Worker restarted during upload — use Retry Upload to resume"),
    }
    db = SESSION_LOCAL()
    try:
        stuck = db.query(Runs).filter(Runs.status.in_(list(RECOVERY_MAP))).all()
        for run in stuck:
            new_status, detail = RECOVERY_MAP[run.status]
            logger.warning(f"recovering stuck run '{run.name}' (status={run.status}) → {new_status}")
            run.status   = new_status
            run.progress = None
            db.flush()
            add_run_status_history(run_uuid=run.uuid, status=new_status, db=db, detail=detail)
        db.commit()
        if stuck:
            logger.info(f"recovered {len(stuck)} stuck run(s)")

        # directory stability: a directory upload interrupted by the restart
        stuck_dirs = db.query(RunDirectories).filter(RunDirectories.state == dir_stability.UPLOADING).all()
        for row in stuck_dirs:
            logger.warning(f"recovering stuck directory upload '{row.name}' (run {row.run_uuid}) → failed")
            row.state    = dir_stability.FAILED
            row.progress = None
            row.detail   = "Worker restarted during upload — use Retry to resume"
        db.commit()
    except Exception as e:
        logger.error(f"failed to recover stuck runs: {e}", exc_info=True)
        db.rollback()
    finally:
        db.close()


def recover_auto_runs():
    """
    On worker startup, find any runs stuck in 'running_finished' with
    sent_to_tre=auto that have no pending RabbitMQ event (e.g. after a
    restart). Re-publishes run_checksum_requested for each so they
    resume the pipeline automatically without manual intervention.
    """
    db = SESSION_LOCAL()
    try:
        stranded = (
            db.query(Runs)
            .join(Sequencers, Runs.sequencer_uuid == Sequencers.uuid)
            .filter(
                Runs.status == "running_finished",
                Runs.is_deleted == False,
                Sequencers.sent_to_tre == "auto",
            )
            .all()
        )
        if not stranded:
            return

        from services.publisher import publish
        logger.info(f"found {len(stranded)} stranded auto run(s) in 'running_finished' — re-queuing")
        for run in stranded:
            logger.info(f"re-queuing run_checksum_requested for '{run.name}' (sequencer_uuid={run.sequencer_uuid})")
            publish("run_checksum_requested", run.name, run.sequencer_uuid)
    except Exception as e:
        logger.error(f"failed to recover auto runs: {e}", exc_info=True)
    finally:
        db.close()


def _connect_rabbitmq(label: str):
    """Connect to RabbitMQ with retries. Returns a pika BlockingConnection."""
    for attempt in range(1, 11):
        try:
            return pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
        except Exception as e:
            logger.warning(f"[{label}] attempt {attempt}/10 failed to connect to RabbitMQ: {e} — retrying in 5s...")
            time.sleep(5)
    logger.error(f"[{label}] could not connect to RabbitMQ after 10 attempts, exiting.")
    sys.exit(1)


CONSUMER_RECONNECT_DELAY = 5  # seconds between reconnect attempts of a background consumer


def _consume_forever(label: str, setup):
    """
    Run a background consumer and reconnect whenever its connection ends (RabbitMQ restarted,
    network lost), so it never stops quietly while the rest of the worker keeps running.
    setup(connection, channel) declares the queue and registers the callback. SystemExit from
    _connect_rabbitmq is caught too: in a thread it would end only this thread, not the worker.
    """
    while True:
        try:
            connection = _connect_rabbitmq(label)
            channel    = connection.channel()
            setup(connection, channel)
            channel.start_consuming()
            logger.warning(f"{label} consumer stopped consuming — reconnecting in {CONSUMER_RECONNECT_DELAY}s")
        except (Exception, SystemExit) as e:
            logger.error(f"{label} consumer stopped: {e} — reconnecting in {CONSUMER_RECONNECT_DELAY}s")
        time.sleep(CONSUMER_RECONNECT_DELAY)


def _setup_events(connection, channel):
    channel.queue_declare(queue=QUEUE_EVENTS, durable=True)
    channel.basic_qos(prefetch_count=1)
    channel.basic_consume(queue=QUEUE_EVENTS, on_message_callback=on_message)
    logger.info(f"events consumer ready on queue '{QUEUE_EVENTS}'")


def _setup_checksum(connection, channel):
    channel.queue_declare(queue=QUEUE_CHECKSUM, durable=True)
    _watch_limit(connection, channel, "pipeline_parallel_checksums")
    channel.basic_consume(queue=QUEUE_CHECKSUM, on_message_callback=on_pipeline_message)
    logger.info(f"checksum consumer ready on queue '{QUEUE_CHECKSUM}'")


def _setup_pipeline(connection, channel):
    channel.queue_declare(queue=QUEUE_PIPELINE, durable=True)
    # prefetch_count = pipeline_parallel_runs: how many pipeline tasks run at once.
    # 1 keeps uploads to one run at a time, so they do not share the network link.
    _watch_limit(connection, channel, "pipeline_parallel_runs")
    channel.basic_consume(queue=QUEUE_PIPELINE, on_message_callback=on_pipeline_message)
    logger.info(f"pipeline consumer ready on queue '{QUEUE_PIPELINE}'")


def _start_events_consumer():
    """
    Consumes runs_events in a daemon thread: run_created and run_completed, fast DB operations
    that must never be blocked by a long upload on the pipeline queue.
    """
    _consume_forever("events", _setup_events)


def _start_checksum_consumer():
    """
    Consumes runs_checksum in a daemon thread with its own connection (pika connections are
    not thread-safe), so a finished run is hashed while other runs upload; its upload then
    waits in runs_pipeline.
    """
    _consume_forever("checksum", _setup_checksum)


def start():
    recover_stuck_runs()
    recover_auto_runs()

    # Start the fast events consumer in a daemon thread so run_created /
    # run_completed are always processed immediately, even during long uploads.
    t = threading.Thread(target=_start_events_consumer, daemon=True, name="events-consumer")
    t.start()

    # TRE confirmations are polled here, outside the pipeline queue, so a run
    # waiting for the TRE does not block the next upload.
    threading.Thread(target=_verifier_loop, daemon=True, name="verifier").start()

    threading.Thread(target=_start_checksum_consumer, daemon=True, name="checksum-consumer").start()

    # The pipeline queue is consumed here, in the main thread. If the connection ends (RabbitMQ
    # restarted), reconnect instead of exiting: tasks already running keep going in their own
    # threads; their ack fails on the old channel, RabbitMQ delivers them again, and the per-run
    # guard and the handlers' status checks discard the duplicate.
    logger.info(f"waiting for messages on queues '{QUEUE_EVENTS}', '{QUEUE_CHECKSUM}' (threads) and '{QUEUE_PIPELINE}' (main). press Ctrl+C to stop.")
    _consume_forever("pipeline", _setup_pipeline)


if __name__ == "__main__":
    start()
