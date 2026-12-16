from sqlalchemy import Column, Integer, BigInteger, String, Text, Boolean, ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from db.base_class import Base


class RunFiles(Base):
    """
    Per-file record for files sent early by directory stability.
    (size, mtime_ns) is the file state at hashing time — it lets finalization
    reuse the digest instead of re-hashing, skip the re-upload, and lets the
    watcher detect files that changed after they were sent.

    The S3 proxy refuses overwrites. When a sent file changes and a person chooses
    "send changed files as a new revision", revision goes up and the file is sent again
    as <name>.rev<N>.<ext> (see dir_stability.revision_path). When they choose "keep the
    version in the TRE", kept is set: (size, mtime_ns, sha256) stay those of the sent copy,
    later local changes are ignored and the manifest lists the sent digest.

    The TRE checks the set of hashes of every object under the run's prefix, and after a
    successful check moves them all out of the inbox. So:
      replaced_sha256  digests of earlier copies still in the inbox (one per line) — listed in the
                       manifest, otherwise the TRE counts the old copy as an extra file
      confirmed        the TRE confirmed this file and moved it out of the inbox — a later manifest
                       (the run got new data) must not list it any more
    """
    __tablename__ = "run_files"
    __table_args__ = (UniqueConstraint("run_uuid", "rel_path", name="uq_run_files_run_path"),)

    id       = Column(Integer, primary_key=True, index=True)
    run_uuid = Column(PG_UUID(as_uuid=True), ForeignKey("runs.uuid"), nullable=False, index=True)
    rel_path = Column(String, nullable=False)   # relative to the run folder, "/" separated
    size     = Column(BigInteger, nullable=False)
    mtime_ns = Column(BigInteger, nullable=False)
    sha256   = Column(String(64), nullable=False)
    uploaded = Column(Boolean, nullable=False, default=False, server_default="false")
    revision = Column(Integer, nullable=False, default=1, server_default="1")
    kept     = Column(Boolean, nullable=False, default=False, server_default="false")
    replaced_sha256 = Column(Text, nullable=True)
    confirmed       = Column(Boolean, nullable=False, default=False, server_default="false")
