"""
The instrument's S3 folder (slug): case is kept, a rename keeps it, and it locks once the instrument has runs.

Run inside the backend container:
    docker exec fastapi_gateway_backend python -m pytest tests -q
"""
import os
import sys

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db.base  # noqa: F401 — registers all models
from db.base_class import Base
from db.models.runs import Runs
from db.models.sequencers import Sequencers
from db.repositories import sequencers as repo
from schemas.sequencers import SequencerCreate, SequencerUpdate


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[Sequencers.__table__, Runs.__table__])
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def make(db, name="AVITI", slug=None):
    return repo.create_new_sequencer(SequencerCreate(name=name, slug=slug, location="/runs/aviti"), db)


def test_slug_from_name_when_empty(db):
    assert make(db, name="NovaSeq X 01").slug == "novaseq-x-01"


def test_slug_case_is_kept(db):
    assert make(db, name="Aviti machines", slug="AVITI").slug == "AVITI"


@pytest.mark.parametrize("bad", ["AVITI/x", "a b", "-x", "x.y"])
def test_bad_slug_is_refused(bad):
    with pytest.raises(ValidationError):
        SequencerCreate(name="Aviti", slug=bad, location="/runs/a")
    with pytest.raises(ValidationError):
        SequencerUpdate(slug=bad)


def test_same_folder_in_other_case_is_refused(db):
    make(db, name="Aviti one", slug="AVITI")
    with pytest.raises(HTTPException) as e:
        make(db, name="Aviti two", slug="aviti")
    assert "S3 folder" in e.value.detail


def test_rename_keeps_slug(db):
    s = make(db, name="Aviti machines", slug="AVITI")
    s = repo.update_sequencer(s.uuid, SequencerUpdate(name="AVITI shared SMB"), db)
    assert s.name == "AVITI shared SMB" and s.slug == "AVITI"


def test_slug_can_change_without_runs(db):
    s = make(db, name="Aviti machines")
    assert repo.update_sequencer(s.uuid, SequencerUpdate(slug="AVITI"), db).slug == "AVITI"


def test_slug_locked_once_runs_exist(db):
    s = make(db, name="Aviti machines", slug="AVITI")
    db.add(Runs(name="M1/20261216_run", sequencer_uuid=s.uuid, status="running"))
    db.commit()
    assert repo.get_sequencer_by_uuid(s.uuid, db).has_runs is True
    with pytest.raises(HTTPException) as e:
        repo.update_sequencer(s.uuid, SequencerUpdate(slug="aviti2"), db)
    assert "cannot change" in e.value.detail
    # sending the same folder again (an ordinary edit) is fine
    assert repo.update_sequencer(s.uuid, SequencerUpdate(slug="AVITI", name="Aviti x"), db).slug == "AVITI"
