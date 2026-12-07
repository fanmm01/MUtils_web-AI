"""Optional float32 candidate ranking over a verified dense snapshot."""

from __future__ import annotations

import hashlib
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import numpy as np
except ImportError:
    np = None


@dataclass(frozen=True, slots=True)
class DenseMatrix:
    values: Any
    max_norm: float


def matrix_for(rows: list[dict], ref: str, root: Path | None) -> DenseMatrix | None:
    if np is None:
        return None
    shape = (len(rows), len(rows[0]["vector"]))
    file = root / f"{ref}.float32.npy" if root is not None else None
    matrix = _load(file, shape) if file is not None else None
    if matrix is None:
        with np.errstate(over="ignore", invalid="ignore"):
            matrix = np.asarray([row["vector"] for row in rows], dtype=np.float32)
        if matrix.shape != shape or not np.isfinite(matrix).all():
            return None
        if file is not None:
            _save(file, matrix)
    matrix.setflags(write=False)
    norms = np.einsum("ij,ij->i", matrix, matrix, dtype=np.float64)
    return DenseMatrix(matrix, math.sqrt(float(norms.max())))


def _load(file: Path, shape: tuple[int, int]):
    try:
        digest_path = file.with_suffix(".sha256")
        digest = digest_path.read_text(encoding="ascii").strip()
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return None
            stream.seek(0)
            matrix = np.load(stream, allow_pickle=False)
        if matrix.dtype == np.float32 and matrix.shape == shape and np.isfinite(matrix).all():
            return matrix
    except (OSError, ValueError, EOFError, TypeError, AttributeError):
        return None
    return None


def _save(file: Path, matrix) -> None:
    temp = stamp = None
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=file.parent, mode="w+b", delete=False) as stream:
            temp = Path(stream.name)
            np.save(stream, matrix, allow_pickle=False)
            stream.seek(0)
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        with tempfile.NamedTemporaryFile(dir=file.parent, mode="w", delete=False) as stream:
            stamp = Path(stream.name)
            stream.write(digest)
        os.replace(temp, file)
        os.replace(stamp, file.with_suffix(".sha256"))
    except OSError:
        return
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
        if stamp is not None:
            stamp.unlink(missing_ok=True)


def dense_candidates(matrix: DenseMatrix, query: list[float], k: int) -> range | list[int]:
    count, dimension = matrix.values.shape
    if k >= count:
        return range(count)
    with np.errstate(over="ignore", invalid="ignore"):
        approximate = matrix.values @ np.asarray(query, dtype=np.float32)
    if not np.isfinite(approximate).all():
        return range(count)
    # Bound both input rounding and accumulation error. Re-score every row that
    # could cross the selection boundary, preserving the reference ordering.
    epsilon = float(np.finfo(np.float32).eps)
    rounding = (dimension + 4) * epsilon
    if rounding >= 0.5:
        return range(count)
    norm = math.hypot(*query)
    if not math.isfinite(norm):
        return range(count)
    error = rounding / (1 - rounding) * matrix.max_norm * norm
    error += float(np.finfo(np.float32).tiny) * (dimension + 2) * max(1.0, norm, matrix.max_norm)
    cutoff = float(approximate[np.argpartition(approximate, count - k)[count - k]])
    return np.flatnonzero(approximate.astype(np.float64) >= cutoff - 2 * error).tolist()
