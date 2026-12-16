"""
Runs one folder level down (run_depth 2), the split script, and manifests that match what the
TRE inbox really holds: earlier copies of re-sent files are listed, confirmed files are not.

Run inside the backend container:
    docker exec fastapi_gateway_backend python -m pytest tests -q
"""
import hashlib
import os
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db.base  # noqa: F401 — registers all models
from db.base_class import Base
from db.models.runs import Runs
from db.models.run_directories import RunDirectories
from db.models.run_files import RunFiles
from db.models.runs_status_history import RunsStatusHistory
from services import conflict, dir_stability as ds, run_layout, watcher, worker
from services.checksum import create_checksum_file
from scripts import split_nested_runs


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(path, data: bytes = b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


@pytest.fixture
def vitari(tmp_path):
    """location/VR264401/<runs>, plus folders that are excluded."""
    loc = tmp_path / "vitari"
    for d in ["VR264401/20261207_VR264401_fs_to_img_fc_FS1", "VR264401/20261214_VR264401_CFG_VIT_20261214",
              "VR264401/20261215_VR264401_CFG_VIT_20261215", "AV234102/20261201_AV234102_x",
              "lost+found", "test_data/t1", ".snapshots/s1"]:
        (loc / d).mkdir(parents=True)
    return loc


EXCL = ["AV234102", "lost+found", "test_data", "*_FS1", "*_FS2"]


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        Runs.__table__, RunDirectories.__table__, RunFiles.__table__, RunsStatusHistory.__table__,
    ])
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


# ── run_layout ────────────────────────────────────────────────────────────────

def test_depth_1_lists_every_folder(vitari):
    assert run_layout.list_runs(str(vitari), 1, EXCL) == [".snapshots", "AV234102", "VR264401", "lost+found", "test_data"]


def test_depth_2_lists_runs_one_level_down_and_applies_exclusions(vitari):
    assert run_layout.list_runs(str(vitari), 2, EXCL) == [
        "VR264401/20261214_VR264401_CFG_VIT_20261214",
        "VR264401/20261215_VR264401_CFG_VIT_20261215",
    ]


def test_watcher_backfills_nested_runs(vitari, db, monkeypatch):
    monkeypatch.setattr(watcher, "SESSION_LOCAL", lambda: sessionmaker(bind=db.get_bind())())
    monkeypatch.setattr(watcher, "publish", lambda *a, **k: None)
    seq = SimpleNamespace(uuid=uuid4(), name="Vitari", location=str(vitari), run_depth=2, exclusions=EXCL,
                          type=SimpleNamespace(completion_method="directory_stability"))
    watcher.scan_existing_runs(seq)
    watcher.scan_existing_runs(seq)    # the periodic rescan adds nothing twice
    names = sorted(r.name for r in db.query(Runs).all())
    assert names == ["VR264401/20261214_VR264401_CFG_VIT_20261214", "VR264401/20261215_VR264401_CFG_VIT_20261215"]


# ── split script ──────────────────────────────────────────────────────────────

def test_split_moves_sent_files_to_one_run_per_sub_folder(vitari, db):
    seq = SimpleNamespace(uuid=uuid4(), name="Vitari", slug="vitari", location=str(vitari), run_depth=1, exclusions=EXCL)
    old = Runs(name="VR264401", sequencer_uuid=seq.uuid, status="transfer_conflict")
    db.add(old)
    db.flush()
    a, b, fs = "20261214_VR264401_CFG_VIT_20261214", "20261215_VR264401_CFG_VIT_20261215", "20261207_VR264401_fs_to_img_fc_FS1"
    for rel, uploaded in [(f"{a}/Alignment/L1R01C01S1.aln", True), (f"{a}/Location/x.txt", True),
                          (f"{b}/Alignment/L1R01C01S1.aln", False), (f"{fs}/f.txt", True), ("root.txt", True)]:
        db.add(RunFiles(run_uuid=old.uuid, rel_path=rel, size=1, mtime_ns=1, sha256="0" * 64, uploaded=uploaded))
    db.add(RunDirectories(run_uuid=old.uuid, name=a, state=ds.CONFLICT, detail="Directory changed after it was sent."))
    db.add(RunDirectories(run_uuid=old.uuid, name=b, state=ds.SENT))
    db.commit()

    lines = []
    totals = split_nested_runs.plan_and_split(seq, db, out=lines.append)
    db.commit()

    assert seq.run_depth == 2
    assert totals == {"old_runs": 1, "new_runs": 2, "files_moved": 3, "files_left": 2}
    runs = {r.name: r for r in db.query(Runs).all()}
    assert runs["VR264401"].is_deleted is True
    ra, rb = runs[f"VR264401/{a}"], runs[f"VR264401/{b}"]
    assert ra.status == "transfer_conflict" and rb.status == "running"
    files_a = {f.rel_path: f.uploaded for f in db.query(RunFiles).filter_by(run_uuid=ra.uuid)}
    assert files_a == {"Alignment/L1R01C01S1.aln": True, "Location/x.txt": True}
    assert [f.rel_path for f in db.query(RunFiles).filter_by(run_uuid=rb.uuid)] == ["Alignment/L1R01C01S1.aln"]
    assert db.query(RunDirectories).count() == 0
    detail = db.query(RunsStatusHistory).filter_by(run_uuid=ra.uuid, status="transfer_conflict").one().detail
    assert "changed after it was sent" in detail
    assert any("root.txt" in l for l in lines)

    # S3 path is unchanged: <slug>/<run name>/<rel> == <slug>/VR264401/<sub-folder>/<rel>
    assert os.path.join(ra.name, "Alignment/L1R01C01S1.aln") == f"VR264401/{a}/Alignment/L1R01C01S1.aln"


def test_split_dry_run_changes_nothing(vitari, db, monkeypatch):
    from db.models.sequencers import Sequencers
    seq = SimpleNamespace(uuid=uuid4(), name="Vitari", slug="vitari", location=str(vitari), run_depth=1, exclusions=EXCL)
    db.add(Runs(name="VR264401", sequencer_uuid=seq.uuid, status="running"))
    db.commit()
    split_nested_runs.plan_and_split(seq, db, out=lambda _: None)
    db.rollback()
    assert [r.name for r in db.query(Runs).filter_by(is_deleted=False)] == ["VR264401"]


# ── manifests that match the TRE inbox ────────────────────────────────────────

@pytest.fixture
def run_env(tmp_path, db):
    seq = SimpleNamespace(uuid=uuid4(), location=str(tmp_path), slug="vitari", sent_to_tre="auto", exclusions=[],
                          type=SimpleNamespace(completion_method="directory_stability", dir_stability_minutes=10, run_stability_minutes=60))
    run = Runs(name="RUN", sequencer_uuid=seq.uuid, status="transfer_conflict")
    db.add(run)
    db.commit()
    return SimpleNamespace(seq=seq, run=run, db=db, folder=tmp_path / "RUN", tmp=tmp_path)


def sent(env, rel, data):
    write(env.folder / rel, data)
    st = os.stat(env.folder / rel)
    env.db.add(RunFiles(run_uuid=env.run.uuid, rel_path=rel, size=st.st_size, mtime_ns=st.st_mtime_ns, sha256=sha(data), uploaded=True))
    env.db.commit()


def manifest(env):
    out = env.tmp / f"m{uuid4().hex}"
    path = create_checksum_file("RUN", env.seq.location, out_dir=str(out), **ds.manifest_inputs(env.run.uuid, env.db))
    return sorted(open(path).read().split())


def test_new_revision_keeps_the_old_copy_in_the_manifest(run_env):
    sent(run_env, "D/a.aln", b"v1")
    sent(run_env, "D/b.txt", b"b")
    write(run_env.folder / "D/a.aln", b"v2-longer")
    conflict.resolve(run_env.run, run_env.seq, run_env.db, conflict.SEND_NEW_REVISION)
    f = run_env.db.query(RunFiles).filter_by(rel_path="D/a.aln").one()
    assert f.replaced_sha256 == sha(b"v1")
    # TRE inbox then holds a.aln (v1), a.rev2.aln (v2) and b.txt — the manifest lists all three
    assert manifest(run_env) == sorted([sha(b"v1"), sha(b"v2-longer"), sha(b"b")])


def test_confirmed_files_are_left_out_and_confirmation_clears_old_copies(run_env):
    sent(run_env, "D/a.aln", b"v1")
    run_env.db.query(RunFiles).filter_by(rel_path="D/a.aln").one().replaced_sha256 = sha(b"v0")
    run_env.db.commit()
    assert ds.mark_confirmed(run_env.run.uuid, run_env.db) == 1
    f = run_env.db.query(RunFiles).filter_by(rel_path="D/a.aln").one()
    assert (f.confirmed, f.replaced_sha256) == (True, None)

    # new data after confirmation: only the new file is in the inbox, only it is listed
    write(run_env.folder / "D/new.txt", b"new")
    assert manifest(run_env) == [sha(b"new")]


def test_confirmed_file_changed_and_resent_lists_only_the_new_copy(run_env):
    sent(run_env, "D/a.aln", b"v1")
    ds.mark_confirmed(run_env.run.uuid, run_env.db)        # v1 left the inbox for storage
    write(run_env.folder / "D/a.aln", b"v2-longer")
    conflict.resolve(run_env.run, run_env.seq, run_env.db, conflict.SEND_NEW_REVISION)
    f = run_env.db.query(RunFiles).filter_by(rel_path="D/a.aln").one()
    assert (f.revision, f.confirmed, f.replaced_sha256) == (2, False, None)
    assert manifest(run_env) == [sha(b"v2-longer")]


def test_kept_file_is_listed_until_confirmed(run_env):
    sent(run_env, "D/a.aln", b"v1")
    write(run_env.folder / "D/a.aln", b"v2-longer")
    conflict.resolve(run_env.run, run_env.seq, run_env.db, conflict.KEEP_TRE_VERSION)
    assert manifest(run_env) == [sha(b"v1")]
    ds.mark_confirmed(run_env.run.uuid, run_env.db)
    write(run_env.folder / "D/new.txt", b"new")
    assert manifest(run_env) == [sha(b"new")]


def test_verification_success_marks_files_confirmed(run_env, monkeypatch):
    sent(run_env, "D/a.aln", b"v1")
    run_env.run.status = "verifying"
    run_env.db.commit()
    worker._finish_verification(run_env.run, run_env.db, "completed")
    assert run_env.db.query(RunFiles).filter_by(rel_path="D/a.aln").one().confirmed is True


def test_verification_failure_does_not_confirm(run_env):
    sent(run_env, "D/a.aln", b"v1")
    run_env.run.status = "verifying"
    run_env.db.commit()
    worker._finish_verification(run_env.run, run_env.db, "verify_failed", "missing")
    assert run_env.db.query(RunFiles).filter_by(rel_path="D/a.aln").one().confirmed is False
