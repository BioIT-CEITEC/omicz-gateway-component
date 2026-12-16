"""
Where the runs of an instrument are inside its location.

run_depth 1 (default): every folder in the location is a run.

    location/
        RUN_001/...            → run "RUN_001"

run_depth 2: the location holds one folder per flow cell / serial number, and the runs are
one level down. The run name keeps the parent folder, so the S3 path does too
(<prefix><slug>/VR264401/20261214_.../...), and each run gets its own .CHECKSUM.

    location/
        VR264401/
            20261214_VR264401_CFG_VIT_20261214/...   → run "VR264401/20261214_VR264401_CFG_VIT_20261214"
        AV234102/...                                  (skipped if excluded)

With depth 2 the instrument's exclusions also apply to the folders themselves: an excluded
parent (e.g. "AV234102", "lost+found") or run folder (e.g. "*_FS1") is not a run.
"""
import os

from services.checksum import BUILTIN_EXCLUSIONS, _is_excluded


def _subdirs(path: str) -> list[str]:
    try:
        return sorted(e.name for e in os.scandir(path) if e.is_dir())
    except OSError:
        return []


def list_runs(location: str, run_depth: int | None, exclusions: list[str] | None) -> list[str]:
    """Run names found in location, for the given depth."""
    if (run_depth or 1) < 2:
        return _subdirs(location)
    rules = BUILTIN_EXCLUSIONS + (exclusions or [])
    runs = []
    for parent in _subdirs(location):
        if _is_excluded(parent, rules):
            continue
        for child in _subdirs(os.path.join(location, parent)):
            if not _is_excluded(f"{parent}/{child}", rules):
                runs.append(f"{parent}/{child}")
    return runs
