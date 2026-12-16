import fnmatch
import glob
import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable

from core.logger import get_logger

logger = get_logger("checksum")

CHECKSUM_FILENAME = "checksum.CHECKSUM"

# Where run manifests (<hash>.CHECKSUM) are written. Set: <CHECKSUM_DIR>/<instrument slug>/<run name>/,
# so nothing is written into the instrument folders and they can be mounted read-only.
# Unset: inside the run folder.
CHECKSUM_DIR = os.getenv("CHECKSUM_DIR") or None


def manifest_dir(sequencer_location: str, sequencer_slug: str, run_name: str) -> str:
    """Folder that holds the run's manifest."""
    if CHECKSUM_DIR:
        return os.path.join(CHECKSUM_DIR, sequencer_slug, run_name)
    return os.path.join(sequencer_location, run_name)


def _manifest_dirs(sequencer_location: str, sequencer_slug: str, run_name: str) -> list[str]:
    """The manifest folder, then the run folder, where versions before CHECKSUM_DIR wrote it."""
    dirs = [manifest_dir(sequencer_location, sequencer_slug, run_name)]
    run_folder = os.path.join(sequencer_location, run_name)
    return dirs if run_folder in dirs else dirs + [run_folder]


def find_manifest(sequencer_location: str, sequencer_slug: str, run_name: str, filename: str) -> str | None:
    """Path of the run's manifest with this name, or None."""
    for d in _manifest_dirs(sequencer_location, sequencer_slug, run_name):
        path = os.path.join(d, filename)
        if os.path.isfile(path):
            return path
    return None


def remove_manifests(sequencer_location: str, sequencer_slug: str, run_name: str) -> None:
    """Delete the run's manifests before a fresh checksum. One in a read-only run folder is left as it is."""
    for d in _manifest_dirs(sequencer_location, sequencer_slug, run_name):
        for f in glob.glob(os.path.join(d, "*.CHECKSUM")):
            try:
                os.remove(f)
                logger.info(f"deleted old checksum file: {f}")
            except OSError as e:
                logger.warning(f"cannot delete old checksum file {f} ({e}) — ignored, it is not uploaded")
_DEFAULT_CHUNK_MB = 5


def _chunk_size() -> int:
    """Read checksum_chunk_size_mb from settings DB at runtime. Falls back to default."""
    from db.repositories.settings import get_setting_int
    return get_setting_int("checksum_chunk_size_mb", _DEFAULT_CHUNK_MB) * 1024 * 1024

# Always exclude hidden files/folders (names starting with ".") regardless of user exclusions.
# This covers macOS resource forks (._*), SMB temp files (.smbdelete*), .DS_Store, etc.
BUILTIN_EXCLUSIONS = [".*"]


def _is_excluded(relative_path: str, exclusions: list[str]) -> bool:
    """
    Return True if relative_path matches any exclusion pattern.
    Supports exact filenames, subfolder names, and glob patterns (e.g. *.png).
    Matching is done against:
      - the full relative path  (e.g. thumbnails/image.png)
      - the filename only       (e.g. image.png)
      - each parent directory   (e.g. thumbnails)
    """
    if not exclusions:
        return False
    parts = relative_path.replace("\\", "/").split("/")
    for pattern in exclusions:
        if fnmatch.fnmatch(relative_path.replace("\\", "/"), pattern):
            return True
        if fnmatch.fnmatch(parts[-1], pattern):
            return True
        for part in parts[:-1]:
            if fnmatch.fnmatch(part, pattern):
                return True
    return False


def _sha256(file_path: str, chunk_callback: Callable | None = None) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(_chunk_size()), b""):
            h.update(chunk)
            if chunk_callback:
                chunk_callback(len(chunk))
    return h.hexdigest()


class HashingAborted(Exception):
    pass


class HashQueue:
    """
    Hash files in a few threads, in the given order, so an upload can start on each file as soon
    as its digest is known instead of after the last one (upload_file_list(ready=queue.wait)).
    on_bytes(n) is called as data is read, from the hashing threads.
    Call abort() when the upload ends early: files not hashed yet are skipped, and wait() on them
    raises HashingAborted.
    """

    def __init__(self, paths: list[str], on_bytes: Callable | None = None, max_workers: int | None = None):
        self._done     = {p: threading.Event() for p in paths}
        self._digests: dict[str, str] = {}
        self._errors: dict[str, BaseException] = {}
        self._aborted  = threading.Event()
        self._on_bytes = on_bytes
        pool = ThreadPoolExecutor(max_workers=max_workers or min(4, os.cpu_count() or 1))
        for p in paths:
            pool.submit(self._hash, p)
        pool.shutdown(wait=False)   # the queued files still run; nothing new is added

    def _chunk(self, n: int):
        if self._aborted.is_set():
            raise HashingAborted()
        if self._on_bytes:
            self._on_bytes(n)

    def _hash(self, path: str):
        try:
            if self._aborted.is_set():
                raise HashingAborted()
            self._digests[path] = _sha256(path, self._chunk)
        except BaseException as e:
            self._errors[path] = e
        finally:
            self._done[path].set()

    def wait(self, path: str) -> str:
        """The file's sha256 once it is hashed; raises what hashing it raised."""
        self._done[path].wait()
        if path in self._errors:
            raise self._errors[path]
        return self._digests[path]

    def abort(self):
        self._aborted.set()


def _checksum_one(file_path: str, run_folder: str, exclusions: list[str], chunk_callback: Callable | None = None,
                  known_digests: dict | None = None):
    """
    Checksum a single file. Returns (relative_path, digest, file_size, mtime_ns) or None if excluded.
    size and mtime are taken before hashing — the state the digest belongs to.
    known_digests {rel_path: (size, mtime_ns, sha256)}: reuse the digest when size and mtime are unchanged.
    """
    relative = os.path.relpath(file_path, run_folder)
    if _is_excluded(relative, BUILTIN_EXCLUSIONS + exclusions):
        logger.info(f"excluded (skipped): {relative}")
        return None
    st   = os.stat(file_path)
    size = st.st_size
    known = (known_digests or {}).get(relative.replace(os.sep, "/"))
    if known and known[0] == size and known[1] == st.st_mtime_ns:
        if chunk_callback:
            chunk_callback(size)
        logger.info(f"checksum reused (unchanged since sent): {relative}")
        return (relative, known[2], size, st.st_mtime_ns)
    digest = _sha256(file_path, chunk_callback=chunk_callback)
    logger.info(f"checksummed: {relative}")
    return (relative, digest, size, st.st_mtime_ns)


def create_checksum_file(
    run_name: str,
    sequencer_location: str,
    exclusions: list[str] | None = None,
    on_progress: Callable | None = None,
    known_digests: dict | None = None,
    on_digest: Callable | None = None,
    out_dir: str | None = None,
    fixed_digests: dict | None = None,
    skip_files: dict | None = None,
    extra_digests: list | None = None,
) -> str:
    """
    Walk every file inside the run folder, compute SHA256 for each in parallel.
    Calls on_progress(done, total, bytes_done, total_bytes) after each file completes,
    and also every PROGRESS_CHUNK_BYTES read within a large file.
    known_digests: {rel_path: (size, mtime_ns, sha256)} of files hashed before — reused when unchanged.
    on_digest(rel_path, size, mtime_ns, sha256) is called for every file, so the caller can
    record digests (resume after a failure, skip re-hashing on retry).
    out_dir: folder the manifest is written to (see manifest_dir); default the run folder.
    fixed_digests: {rel_path: sha256} listed as given and never hashed — files whose TRE copy was
    kept after they changed locally (also when they were deleted since).
    skip_files: {rel_path: (size, mtime_ns) or None} left out of the manifest — files the TRE already
    confirmed and moved out of its inbox. A file is left out while its size and mtime are unchanged
    (None: always).
    extra_digests: digests listed in addition — earlier copies of files sent again as a new revision,
    which are still in the TRE inbox next to the new copy.
    """
    PROGRESS_CHUNK_BYTES = 500 * 1024 * 1024  # report every 500 MB within a file

    run_folder    = os.path.join(sequencer_location, run_name)
    out_dir       = out_dir or run_folder
    checksum_path = os.path.join(out_dir, CHECKSUM_FILENAME)

    if not os.path.isdir(run_folder):
        raise RuntimeError(f"Run folder is not accessible (network share may be disconnected): {run_folder}")

    # if a *.CHECKSUM file already exists (e.g. retry after failed upload), reuse it
    existing = glob.glob(os.path.join(out_dir, "*.CHECKSUM"))
    if existing:
        logger.info(f"checksum file already exists — skipping creation: {os.path.basename(existing[0])}")
        return existing[0]

    os.makedirs(out_dir, exist_ok=True)

    # collect all file paths first (fast walk — no hashing yet)
    all_exclusions = BUILTIN_EXCLUSIONS + (exclusions or [])
    fixed_digests  = fixed_digests or {}
    skip_files     = skip_files or {}
    file_paths = []
    for root, dirs, files in os.walk(run_folder):
        for filename in files:
            if filename.endswith(".CHECKSUM"):   # manifests are not part of the run data
                continue
            fp = os.path.join(root, filename)
            relative = os.path.relpath(fp, run_folder)
            rel = relative.replace(os.sep, "/")
            if _is_excluded(relative, all_exclusions) or rel in fixed_digests:
                continue
            if rel in skip_files:
                sent = skip_files[rel]
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if sent is None or (st.st_size, st.st_mtime_ns) == tuple(sent):
                    continue
            file_paths.append(fp)

    total_files = len(file_paths)
    total_bytes = sum(os.path.getsize(p) for p in file_paths if os.path.isfile(p))

    _lock         = threading.Lock()
    _done_files   = [0]
    _done_bytes   = [0]
    _partial_bytes = [0]   # bytes read mid-file across all active threads

    entries = [(rel, sha) for rel, sha in fixed_digests.items()] + [("", sha) for sha in (extra_digests or [])]

    logger.info(f"checksumming {total_files} files ({_fmt_bytes(total_bytes)}) using {min(4, os.cpu_count() or 1)} threads")

    max_workers = min(4, os.cpu_count() or 1)

    def _make_chunk_callback():
        """Returns a per-file chunk callback that accumulates bytes and reports progress."""
        since_last = [0]

        def chunk_cb(n_bytes: int):
            with _lock:
                _partial_bytes[0] += n_bytes
            since_last[0] += n_bytes
            if since_last[0] >= PROGRESS_CHUNK_BYTES:
                since_last[0] = 0
                if on_progress:
                    with _lock:
                        df = _done_files[0]
                        db = _done_bytes[0] + _partial_bytes[0]
                    on_progress(df, total_files, db, total_bytes)
        return chunk_cb

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_checksum_one, fp, run_folder, exclusions or [], _make_chunk_callback(), known_digests): fp
            for fp in file_paths
        }
        for future in as_completed(futures):
            result = future.result()
            with _lock:
                _done_files[0] += 1
                if result is not None:
                    relative, digest, size, mtime_ns = result
                    entries.append((relative, digest))
                    if on_digest:
                        on_digest(relative.replace(os.sep, "/"), size, mtime_ns, digest)
                    _done_bytes[0] += size
                    _partial_bytes[0] = max(0, _partial_bytes[0] - size)
                df = _done_files[0]
                db = _done_bytes[0]
            if on_progress:
                on_progress(df, total_files, db, total_bytes)

    # sort by hash — deterministic regardless of OS/filesystem walk order
    entries.sort(key=lambda e: e[1])

    logger.info(f"checksum array is: {entries}")

    with open(checksum_path, "w") as f:
        f.write("\n".join(digest for _, digest in entries) + "\n")

    logger.info(f"checksum file written: {len(entries)} files")

    # hash the checksum file itself and rename to <hash>.CHECKSUM
    file_hash  = _sha256(checksum_path)
    final_path = os.path.join(out_dir, f"{file_hash}.CHECKSUM")
    os.rename(checksum_path, final_path)

    logger.info(f"checksum file renamed to: {file_hash}.CHECKSUM")
    return final_path


def find_file_by_hash(run_folder: str, target_hash: str) -> str | None:
    """
    Walk the run folder and return the relative path of the file whose
    SHA256 matches target_hash. Returns None if not found.
    """
    logger.info(f"scanning run folder to resolve hash {target_hash}: {run_folder}")
    for root, dirs, files in os.walk(run_folder):
        for filename in files:
            file_path = os.path.join(root, filename)
            digest    = _sha256(file_path)
            logger.debug(f"checked: {os.path.relpath(file_path, run_folder)} → {digest}")
            if digest == target_hash:
                relative = os.path.relpath(file_path, run_folder)
                logger.info(f"hash match found: {relative}")
                return relative
    logger.warning(f"no file matched hash {target_hash} in {run_folder}")
    return None


def _fmt_bytes(n: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"
