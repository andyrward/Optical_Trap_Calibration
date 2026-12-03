"""Referenced raw files: a manifest of relative paths with sizes and SHA-256 checksums.

Raw instrument files are never copied into the database. A session records a ``raw_root`` and, for every file, its path
relative to that root, its size, its SHA-256 and the original absolute path (for display only). Resolving a file joins the
root with the relative path, checks that the file exists, and checks that its checksum still matches.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath

import pandas as pd

MANIFEST_COLUMNS = ["rel_path", "size_bytes", "sha256", "original_abs_path"]
DEFAULT_PATTERNS = ("*.dat",)
_CHUNK = 1 << 20


class RawFileError(RuntimeError):
    """Base class for problems with a referenced raw file."""


class RawFileMissing(RawFileError):
    """The referenced raw file does not exist under the current raw root."""


class RawFileMismatch(RawFileError):
    """The referenced raw file exists but its size or SHA-256 differs from the manifest."""


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_rel_path(rel: str) -> str:
    """Normalise a relative path to POSIX form and reject absolute paths or any ``..`` component."""
    value = str(rel)
    pure = PurePosixPath(value.replace("\\", "/"))
    windows = PureWindowsPath(value)
    if (
        pure.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or ".." in pure.parts
        or not pure.parts
        or str(pure) == "."
    ):
        raise ValueError(f"Unsafe raw-file path {rel!r}: it must be relative and stay inside the raw root.")
    return str(pure)


def scan_raw_root(raw_root: str | Path, patterns: tuple[str, ...] = DEFAULT_PATTERNS) -> pd.DataFrame:
    """Build a manifest for every file under ``raw_root`` whose name matches one of ``patterns``. Files are only read."""
    root = Path(raw_root)
    if not root.is_dir():
        raise RawFileMissing(f"The raw root {str(root)!r} does not exist or is not a folder.")
    rows = []
    for dirpath, _dirs, files in os.walk(root):
        for name in sorted(files):
            if not any(fnmatch.fnmatch(name, pat) for pat in patterns):
                continue
            full = Path(dirpath) / name
            rel = safe_rel_path(full.relative_to(root).as_posix())
            rows.append(
                {
                    "rel_path": rel,
                    "size_bytes": full.stat().st_size,
                    "sha256": sha256_file(full),
                    "original_abs_path": str(full.resolve()),
                }
            )
    df = pd.DataFrame(rows, columns=MANIFEST_COLUMNS)
    return df.sort_values("rel_path").reset_index(drop=True)


def manifest_for_files(raw_root: str | Path, rel_paths) -> pd.DataFrame:
    """Build manifest rows for specific relative paths under ``raw_root``. A missing file raises ``RawFileMissing``."""
    root = Path(raw_root)
    rows = []
    for rel in sorted({safe_rel_path(r) for r in rel_paths}):
        full = root / rel
        if not full.is_file():
            raise RawFileMissing(f"Raw file {rel!r} is missing under the raw root {str(root)!r}.")
        rows.append({"rel_path": rel, "size_bytes": full.stat().st_size, "sha256": sha256_file(full),
                     "original_abs_path": str(full.resolve())})
    return pd.DataFrame(rows, columns=MANIFEST_COLUMNS).reset_index(drop=True)


def read_manifest(path: str | Path) -> pd.DataFrame:
    df = pd.read_csv(path, dtype={"rel_path": str, "sha256": str, "original_abs_path": str}, keep_default_na=False)
    return df[MANIFEST_COLUMNS]


def write_manifest(df: pd.DataFrame, path: str | Path) -> None:
    df[MANIFEST_COLUMNS].to_csv(path, index=False, lineterminator="\n")


def check_file(raw_root: str | Path, row: pd.Series, *, verify_hash: bool = True) -> str:
    """Return ``ok``, ``missing``, ``size_mismatch`` or ``hash_mismatch`` for one manifest row."""
    full = Path(raw_root) / safe_rel_path(row["rel_path"])
    if not full.is_file():
        return "missing"
    if full.stat().st_size != int(row["size_bytes"]):
        return "size_mismatch"
    if verify_hash and sha256_file(full) != row["sha256"]:
        return "hash_mismatch"
    return "ok"


def verify_manifest(raw_root: str | Path, manifest: pd.DataFrame, *, verify_hash: bool = True) -> pd.DataFrame:
    """Check every manifest row and return the manifest with a ``status`` column."""
    out = manifest.copy()
    out["status"] = [check_file(raw_root, r, verify_hash=verify_hash) for _, r in manifest.iterrows()]
    return out


def resolve_raw_file(raw_root: str | Path, manifest: pd.DataFrame, rel_path: str, *, verify_hash: bool = True) -> Path:
    """Return the path of a referenced raw file after checking that it exists and still matches the manifest.

    Raises ``RawFileMissing`` or ``RawFileMismatch`` with a message that names the file. It never falls back to another file.
    """
    rel = safe_rel_path(rel_path)
    hit = manifest[manifest["rel_path"] == rel]
    if hit.empty:
        raise RawFileError(f"{rel!r} is not in this session's raw-file manifest.")
    row = hit.iloc[0]
    status = check_file(raw_root, row, verify_hash=verify_hash)
    full = Path(raw_root) / rel
    if status == "missing":
        raise RawFileMissing(
            f"Raw file {rel!r} is missing under the raw root {str(raw_root)!r}. "
            f"It was originally at {row['original_abs_path']!r}. If the folder moved, remap the raw root."
        )
    if status != "ok":
        raise RawFileMismatch(
            f"Raw file {str(full)!r} has changed since it was recorded ({status}). "
            "The database will not use it. Restore the original file or reprocess deliberately."
        )
    return full
