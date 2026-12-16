"""
Resolving a transfer conflict (services/conflict.py): sent files that changed afterwards are
either sent again as a new revision (<name>.rev2.<ext>) or the TRE copy is kept.

Run inside the backend container:
    docker exec fastapi_gateway_backend python -m pytest tests -q
"""
import hashlib
import os
import sys
from datetime import datetime, timedelta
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
from services import conflict, dir_stability as ds, tre, worker
from services.checksum import create_checksum_file

T0 = datetime(2026, 12, 16, 9, 0, 0)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(path, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


# ── naming ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rel, rev, expected", [
    ("DIR/Alignment/L1R01C01S1.aln", 1, "DIR/Alignment/L1R01C01S1.aln"),
    ("DIR/Alignment/L1R01C01S1.aln", 2, "DIR/Alignment/L1R01C01S1.rev2.aln"),
    ("DIR/Alignment/L1R01C01S1.aln", 3, "DIR/Alignment/L1R01C01S1.rev3.aln"),
    ("reads/R1.fastq.gz", 2, "reads/R1.rev2.fastq.gz"),
    ("RunInfo", 2, "RunInfo.rev2"),
    ("top.xml", 2, "top.rev2.xml"),
])
def test_revision_path(rel, rev, expected):
    assert ds.revision_path(rel, rev) == expected


def test_conflict_detail_lists_a_few_files_and_counts_the_rest():
    files = [f"D/Alignment/L1R{i:02d}C01S1.aln" for i in range(168)]
    text = ds.conflict_detail("D", files, [])
    assert "Modified (168): D/Alignment/L1R00C01S1.aln" in text
    assert "… and 163 more" in text
    assert "D/Alignment/L1R05C01S1.aln" not in text
    assert "new revision" in text


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        Runs.__table__, RunDirectories.__table__, RunFiles.__table__, RunsStatusHistory.__table__,
    ])
    db = sessionmaker(bind=engine)()
    seq = SimpleNamespace(
        uuid=uuid4(), location=str(tmp_path), slug="m1", sent_to_tre="auto", exclusions=[],
        type=SimpleNamespace(completion_method="directory_stability", dir_stability_minutes=10, run_stability_minutes=60),
    )
    run = Runs(name="RUN", sequencer_uuid=seq.uuid, status="running", checksum_file="old.CHECKSUM")
    db.add(run)
    db.commit()
    folder = tmp_path / "RUN"
    published = []
    yield SimpleNamespace(db=db, seq=seq, run=run, folder=folder, published=published,
                          publish=lambda event, name, seq_uuid, **extra: published.append((event, extra.get("directory"))))
    db.close()


def tick(env, minutes):
    ds.process_run(env.run, env.seq, env.db, env.publish, now=T0 + timedelta(minutes=minutes))


def send_dir(env, name):
    """Record every file in `name` as sent, the way the worker does after an upload."""
    for rel, (size, mtime_ns) in ds.scan_tree(str(env.folder / name), [], prefix=name).items():
        data = (env.folder / rel).read_bytes()
        f = env.db.query(RunFiles).filter_by(run_uuid=env.run.uuid, rel_path=rel).first()
        if f is None:
            f = RunFiles(run_uuid=env.run.uuid, rel_path=rel)
            env.db.add(f)
        f.size, f.mtime_ns, f.sha256, f.uploaded = size, mtime_ns, sha(data), True
    row = env.db.query(RunDirectories).filter_by(run_uuid=env.run.uuid, name=name).first()
    row.state = ds.SENT
    env.db.commit()


def into_conflict(env):
    """D1 with two alignment files is sent, then one grows and one is deleted."""
    write(env.folder / "D1" / "Alignment" / "a.aln", b"a1")
    write(env.folder / "D1" / "Alignment" / "b.aln", b"b1")
    write(env.folder / "D1" / "x.txt", b"x")
    tick(env, 0)
    send_dir(env, "D1")
    write(env.folder / "D1" / "Alignment" / "a.aln", b"a1-grown")
    os.remove(env.folder / "D1" / "Alignment" / "b.aln")
    tick(env, 20)
    assert env.run.status == "transfer_conflict"


def row(env, rel):
    env.db.expire_all()
    return env.db.query(RunFiles).filter_by(run_uuid=env.run.uuid, rel_path=rel).one()


# ── changed_files ─────────────────────────────────────────────────────────────

def test_changed_files_lists_modified_and_deleted_with_next_name(env):
    into_conflict(env)
    info = conflict.changed_files(env.run, env.seq, env.db)
    assert info["accessible"] is True
    assert [m["path"] for m in info["modified"]] == ["D1/Alignment/a.aln"]
    m = info["modified"][0]
    assert m["sent_size"] == 2 and m["size"] == 8 and m["size_changed"] is True
    assert m["next_name"] == "D1/Alignment/a.rev2.aln"
    assert [d["path"] for d in info["deleted"]] == ["D1/Alignment/b.aln"]
    assert info["folders"] == [{"folder": "D1/Alignment", "count": 2}]


def test_changed_files_when_folder_is_gone(env):
    into_conflict(env)
    env.seq.location = str(env.folder / "nowhere")
    assert conflict.changed_files(env.run, env.seq, env.db)["accessible"] is False


# ── send_new_revision ─────────────────────────────────────────────────────────

def test_send_new_revision_bumps_files_and_lets_the_run_continue(env):
    into_conflict(env)
    detail, event = conflict.resolve(env.run, env.seq, env.db, conflict.SEND_NEW_REVISION, by="Ana Admin", now=T0 + timedelta(minutes=30))

    assert event is None                         # directory stability: the watcher carries on
    assert env.run.status == "running" and env.run.checksum_file is None
    a = row(env, "D1/Alignment/a.aln")
    assert (a.revision, a.uploaded) == (2, False)
    b = row(env, "D1/Alignment/b.aln")
    assert (b.revision, b.uploaded) == (2, False)
    assert row(env, "D1/x.txt").revision == 1    # unchanged file untouched
    d1 = env.db.query(RunDirectories).filter_by(name="D1").one()
    assert d1.state == ds.WAITING and d1.detail is None
    assert "a.rev2.aln" in detail and "Ana Admin" in detail
    entry = env.db.query(RunsStatusHistory).filter_by(run_uuid=env.run.uuid, status="running").one()
    assert entry.detail == detail

    # quiet again → queued for upload, no new conflict
    env.published.clear()
    tick(env, 31)
    tick(env, 42)
    assert env.run.status == "running"
    assert ("run_directory_upload_requested", "D1") in env.published


def test_a_second_change_after_rev2_was_sent_offers_rev3(env):
    into_conflict(env)
    conflict.resolve(env.run, env.seq, env.db, conflict.SEND_NEW_REVISION, now=T0 + timedelta(minutes=30))
    send_dir(env, "D1")                           # rev2 of a.aln is sent
    write(env.folder / "D1" / "Alignment" / "a.aln", b"a1-grown-again")
    tick(env, 50)
    assert env.run.status == "transfer_conflict"
    info = conflict.changed_files(env.run, env.seq, env.db)
    assert [m["next_name"] for m in info["modified"]] == ["D1/Alignment/a.rev3.aln"]


def test_directory_upload_sends_revised_files_under_their_new_name(env, monkeypatch, tmp_path):
    into_conflict(env)
    conflict.resolve(env.run, env.seq, env.db, conflict.SEND_NEW_REVISION, now=T0 + timedelta(minutes=30))
    d1 = env.db.query(RunDirectories).filter_by(name="D1").one()
    d1.state = ds.QUEUED
    env.db.commit()

    # the worker opens its own sessions on the same database
    monkeypatch.setattr(worker, "SESSION_LOCAL", lambda: sessionmaker(bind=env.db.get_bind())())
    monkeypatch.setattr(worker, "get_sequencer", lambda uuid: env.seq)
    sent = []

    def upload_file_list(upload_files, slug, on_progress, on_file_done, ready):
        for lp, rp in upload_files:
            ready(lp)
            sent.append(rp)
            on_file_done(lp, rp)

    monkeypatch.setattr(worker, "upload_file_list", upload_file_list)
    worker.handle_run_directory_upload_requested("RUN", env.seq.uuid, "D1")

    assert sent == ["RUN/D1/Alignment/a.rev2.aln"]
    a = row(env, "D1/Alignment/a.aln")
    assert (a.revision, a.uploaded, a.sha256) == (2, True, sha(b"a1-grown"))


def test_full_upload_uses_revision_names_and_skips_kept_files(env, monkeypatch):
    write(env.folder / "a.aln", b"a")
    write(env.folder / "k.aln", b"k")
    write(env.folder / "n.txt", b"n")
    manifest = env.folder.parent / "m.CHECKSUM"
    manifest.write_text("x\n")
    sent = []
    monkeypatch.setattr(tre, "_check_endpoint", lambda: None)
    monkeypatch.setattr(tre, "upload_file_list", lambda files, slug, **kw: sent.extend(rp for _, rp in files))
    tre.send_to_tre("RUN", str(env.folder.parent), "m1", manifest_path=str(manifest),
                    revisions={"a.aln": 2}, skip={"k.aln"})
    assert sorted(sent) == ["RUN/a.rev2.aln", "RUN/m.CHECKSUM", "RUN/n.txt"]
    assert sent[-1] == "RUN/m.CHECKSUM"


# ── keep_tre_version ──────────────────────────────────────────────────────────

def test_keep_tre_version_ignores_later_changes_and_lists_the_sent_digest(env, tmp_path):
    into_conflict(env)
    conflict.resolve(env.run, env.seq, env.db, conflict.KEEP_TRE_VERSION, now=T0 + timedelta(minutes=30))
    assert env.run.status == "running"
    a = row(env, "D1/Alignment/a.aln")
    assert a.kept is True and a.revision == 1 and a.sha256 == sha(b"a1")
    assert row(env, "D1/Alignment/b.aln").kept is True

    # further changes to a kept file are no conflict
    write(env.folder / "D1" / "Alignment" / "a.aln", b"a1-grown-more")
    tick(env, 31)
    tick(env, 45)
    assert env.run.status == "running"
    assert ds.uploaded_files(env.run.uuid, env.db, "D1") == {"D1/x.txt": (1, os.stat(env.folder / "D1" / "x.txt").st_mtime_ns)}

    # the manifest lists the sent digests of both kept files (b.aln is gone locally), not the local one
    out = tmp_path / "manifest"
    path = create_checksum_file("RUN", env.seq.location, out_dir=str(out),
                                fixed_digests=ds.kept_files(env.run.uuid, env.db))
    digests = open(path).read().split()
    assert sorted(digests) == sorted([sha(b"a1"), sha(b"b1"), sha(b"x")])


def test_record_digests_does_not_touch_kept_files(env):
    into_conflict(env)
    conflict.resolve(env.run, env.seq, env.db, conflict.KEEP_TRE_VERSION)
    worker.record_digests(env.run.uuid, {"D1/Alignment/a.aln": (8, 1, sha(b"a1-grown"))}, env.db)
    a = row(env, "D1/Alignment/a.aln")
    assert (a.sha256, a.uploaded) == (sha(b"a1"), True)


# ── other completion methods ─────────────────────────────────────────────────

@pytest.mark.parametrize("sent_to_tre, event", [("auto", "run_checksum_requested"), ("manual", None)])
def test_other_methods_go_to_running_finished(env, sent_to_tre, event):
    into_conflict(env)
    env.seq.type = SimpleNamespace(completion_method="signal")
    env.seq.sent_to_tre = sent_to_tre
    _, got = conflict.resolve(env.run, env.seq, env.db, conflict.SEND_NEW_REVISION)
    assert env.run.status == "running_finished"
    assert got == event


def test_unknown_choice_is_refused(env):
    into_conflict(env)
    with pytest.raises(ValueError):
        conflict.resolve(env.run, env.seq, env.db, "overwrite")
    assert env.run.status == "transfer_conflict"
