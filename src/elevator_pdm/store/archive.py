"""Khóa tiến trình (fcntl.flock) và nén archive an toàn cho file JSON phiên cũ."""

from __future__ import annotations

import errno
import fcntl
import os
import tarfile
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator

from elevator_pdm.store.sqlite_store import SqliteStore


@contextmanager
def process_lock(lock_path: str | Path, blocking: bool = True) -> Iterator[None]:
    """Đặt khóa file độc quyền tránh timer và lệnh CLI thủ công ghi trùng vào `pdm.db`."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            fcntl.flock(fd, flags)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise RuntimeError(
                    f"Đang có tiến trình elevator-pdm khác giữ khóa ({path})."
                ) from exc
            raise
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@dataclass
class ArchiveResult:
    """Kết quả một lượt nén archive dữ liệu JSON phiên cũ."""

    before_day: str
    dry_run: bool
    delete_originals: bool
    eligible_files: int
    skipped_unindexed: int
    archives_created: list[str] = field(default_factory=list)
    deleted_files: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def archive_old_sessions(
    sessions_dir: str | Path,
    store: SqliteStore,
    before_day: str,
    archive_dir: str | Path = "data/archives",
    dry_run: bool = True,
    delete_originals: bool = False,
) -> ArchiveResult:
    """Nén các file JSON có ngày `< before_day` (YYYY-MM-DD) đã có trong `pdm.db` thành `.tar.gz`.

    An toàn mặc định:
    - Chỉ chọn file đã được xác minh nằm trong bảng `trip_features`.
    - Chỉ xóa file gốc khi `dry_run=False` VÀ `delete_originals=True` sau khi kiểm tra đọc lại tar.
    """
    root = Path(sessions_dir)
    out_dir = Path(archive_dir)
    known = store.existing_session_keys()

    groups: dict[tuple[str, str], list[Path]] = defaultdict(list)
    skipped_unindexed = 0

    if root.exists():
        car_dirs = sorted(
            p for p in root.iterdir() if p.is_dir() and p.name.startswith("car")
        )
        for car_dir in car_dirs:
            for file_path in sorted(car_dir.iterdir()):
                name = file_path.name
                if name.startswith(".") or not name.endswith(".json") or len(name) < 10:
                    continue
                day_str = name[:10]
                if day_str >= before_day:
                    continue
                session_key = f"{car_dir.name}/{name}"
                if session_key not in known:
                    skipped_unindexed += 1
                    continue
                ym = day_str[:7]  # YYYY-MM
                groups[(car_dir.name, ym)].append(file_path)

    eligible_total = sum(len(v) for v in groups.values())
    archives_created: list[str] = []
    deleted_files = 0

    if dry_run:
        for (car_name, ym) in sorted(groups):
            archives_created.append(str(out_dir / f"{car_name}_{ym}.tar.gz"))
        return ArchiveResult(
            before_day=before_day,
            dry_run=True,
            delete_originals=delete_originals,
            eligible_files=eligible_total,
            skipped_unindexed=skipped_unindexed,
            archives_created=archives_created,
            deleted_files=0,
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    for (car_name, ym), files in sorted(groups.items()):
        target = out_dir / f"{car_name}_{ym}.tar.gz"
        # Nếu file archive tháng đã tồn tại, tránh ghi đè bằng hậu tố tăng dần
        n = 1
        while target.exists():
            target = out_dir / f"{car_name}_{ym}_{n}.tar.gz"
            n += 1

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=str(out_dir),
                prefix=".tmp_arch_",
                suffix=".tar.gz",
                delete=False,
            ) as tmp_f:
                tmp_path = Path(tmp_f.name)
            with tarfile.open(tmp_path, "w:gz") as tf:
                for fp in files:
                    tf.add(fp, arcname=f"{car_name}/{fp.name}")
            # Xác minh file tar.gz mở đọc được và đủ số thành viên trước khi replace
            with tarfile.open(tmp_path, "r:gz") as tf_check:
                if len(tf_check.getnames()) != len(files):
                    raise RuntimeError(f"Kiểm tra archive thất bại cho {target.name}")
            os.replace(tmp_path, target)
            tmp_path = None
            archives_created.append(str(target))
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        if delete_originals:
            for fp in files:
                fp.unlink()
                deleted_files += 1

    return ArchiveResult(
        before_day=before_day,
        dry_run=False,
        delete_originals=delete_originals,
        eligible_files=eligible_total,
        skipped_unindexed=skipped_unindexed,
        archives_created=archives_created,
        deleted_files=deleted_files,
    )
