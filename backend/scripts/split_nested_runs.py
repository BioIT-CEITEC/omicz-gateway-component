"""
Switch an instrument to run_depth 2 and split its existing runs into one run per sub-folder.

Before: run "VR264401" whose top-level directories are the real runs.
After:  runs "VR264401/20261207_...", "VR264401/20261214_...", ... — each finalized, sent and
        checked by the TRE on its own. S3 paths do not change (<slug>/VR264401/<run>/...), so the
        records of files already sent move to the new runs and nothing is sent twice.

Run on the server, in the backend container. Without --apply it only prints what it would do:
    docker exec fastapi_gateway_backend python -m scripts.split_nested_runs --instrument Vitari
    docker exec fastapi_gateway_backend python -m scripts.split_nested_runs --instrument Vitari --apply

What --apply does, in one transaction:
  - sets the instrument's run_depth to 2
  - per old run, per sub-folder that is a run at depth 2 (exclusions apply):
      creates run "<old>/<sub-folder>" (status running, or transfer_conflict if that directory was
      in conflict), and moves the run_files rows under "<sub-folder>/" to it
  - deletes the old run (soft delete, like the Delete button); files left in it — root files or
    excluded folders — are listed: they stay as they are in the TRE inbox
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db.base  # noqa: F401 — registers all models
from db.models.runs import Runs
from db.models.run_files import RunFiles
from db.models.run_directories import RunDirectories
from db.models.runs_status_history import RunsStatusHistory
from db.models.sequencers import Sequencers
from services import dir_stability, run_layout


def plan_and_split(sequencer, db, out=print) -> dict:
    """Split every depth-1 run of the instrument. Changes the session; the caller commits or rolls back."""
    found = set(run_layout.list_runs(sequencer.location, 2, sequencer.exclusions))
    old_runs = (db.query(Runs)
                .filter(Runs.sequencer_uuid == sequencer.uuid, Runs.is_deleted == False, ~Runs.name.contains("/"))
                .order_by(Runs.name).all())
    totals = {"old_runs": 0, "new_runs": 0, "files_moved": 0, "files_left": 0}

    for old in old_runs:
        children = sorted(name.split("/", 1)[1] for name in found if name.split("/", 1)[0] == old.name)
        files    = db.query(RunFiles).filter(RunFiles.run_uuid == old.uuid).all()
        dirs     = {d.name: d for d in db.query(RunDirectories).filter(RunDirectories.run_uuid == old.uuid).all()}
        out(f"run '{old.name}' ({old.status}): {len(children)} sub-folder run(s), {len(files)} file record(s)")
        totals["old_runs"] += 1

        moved = set()
        for child in children:
            name   = f"{old.name}/{child}"
            prefix = f"{child}/"
            mine   = [f for f in files if f.rel_path.startswith(prefix)]
            row    = dirs.get(child)
            status = dir_stability.RUN_CONFLICT_STATUS if row is not None and row.state == dir_stability.CONFLICT else "running"

            existing = db.query(Runs).filter(Runs.sequencer_uuid == sequencer.uuid, Runs.name == name).first()
            if existing is not None:
                out(f"  = {name}: already exists — moving {len(mine)} file record(s) into it")
                new = existing
            else:
                new = Runs(name=name, sequencer_uuid=sequencer.uuid, status=status, created_at=old.created_at)
                db.add(new)
                db.flush()
                db.add(RunsStatusHistory(run_uuid=new.uuid, status="running",
                                         detail=f"Split from run '{old.name}' (runs are one folder level down)."))
                if status != "running":
                    db.add(RunsStatusHistory(run_uuid=new.uuid, status=status, detail=row.detail))
                sent = sum(1 for f in mine if f.uploaded)
                out(f"  + {name}: {status}, {len(mine)} file record(s) ({sent} sent)")
                totals["new_runs"] += 1

            for f in mine:
                f.run_uuid = new.uuid
                f.rel_path = f.rel_path[len(prefix):]
                moved.add(f.id)
            totals["files_moved"] += len(mine)

        left = [f.rel_path for f in files if f.id not in moved]
        if left:
            shown = ", ".join(left[:5]) + (f" … and {len(left) - 5} more" if len(left) > 5 else "")
            out(f"  ! {len(left)} file record(s) not in any run at depth 2 (stay in the old run): {shown}")
            totals["files_left"] += len(left)

        for d in dirs.values():
            db.delete(d)
        old.is_deleted = True
        db.add(RunsStatusHistory(run_uuid=old.uuid, status="deleted",
                                 detail=f"Split into {len(children)} run(s) one folder level down."))
        out(f"  - '{old.name}' deleted")

    sequencer.run_depth = 2
    return totals


def main(argv=None):
    parser = argparse.ArgumentParser(description="Switch an instrument to run_depth 2 and split its runs.")
    parser.add_argument("--instrument", required=True, help="instrument name or slug")
    parser.add_argument("--apply", action="store_true", help="make the changes (default: only show them)")
    args = parser.parse_args(argv)

    from db.session import SESSION_LOCAL
    db = SESSION_LOCAL()
    try:
        sequencer = (db.query(Sequencers)
                     .filter(Sequencers.is_deleted == False,
                             (Sequencers.name == args.instrument) | (Sequencers.slug == args.instrument))
                     .first())
        if sequencer is None:
            print(f"instrument '{args.instrument}' not found")
            return 1
        if not os.path.isdir(sequencer.location):
            print(f"location '{sequencer.location}' is not accessible from this container")
            return 1
        print(f"instrument '{sequencer.name}' (slug {sequencer.slug}), location {sequencer.location}, "
              f"run_depth {sequencer.run_depth} → 2")
        totals = plan_and_split(sequencer, db)
        print(f"\n{totals['old_runs']} run(s) → {totals['new_runs']} new run(s); "
              f"{totals['files_moved']} file record(s) moved, {totals['files_left']} left")
        if args.apply:
            db.commit()
            print("applied. The watcher picks the new runs up within a few minutes.")
        else:
            db.rollback()
            print("dry run — nothing changed. Add --apply to make these changes.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
