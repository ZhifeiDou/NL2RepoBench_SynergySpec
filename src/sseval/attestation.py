"""Host-owned content identities used to join evaluation-stage artifacts."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Callable, Protocol


class AttestationError(ValueError):
    """A path cannot be represented as a safe immutable content identity."""


_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_CHUNK_SIZE = 1024 * 1024


class _CopyableDigest(Protocol):
    def update(self, data: bytes, /) -> object: ...

    def copy(self) -> "_CopyableDigest": ...

    def digest(self) -> bytes: ...


def _absolute_path(path: str | Path) -> Path:
    """Return a lexical absolute path without resolving any filesystem node."""
    try:
        return Path(os.path.abspath(os.fspath(path)))
    except (OSError, TypeError, ValueError) as exc:
        raise AttestationError(f"invalid attestation path {path!r}: {exc}") from exc


def _is_link_or_reparse(info: os.stat_result) -> bool:
    """Recognize POSIX links and every Windows reparse-point flavor."""
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & _REPARSE_POINT)


def _lstat(path: Path, *, role: str) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise AttestationError(f"cannot stat attested {role} {path}: {exc}") from exc
    if _is_link_or_reparse(info):
        raise AttestationError(f"attested {role} is a link or reparse point: {path}")
    return info


def _validate_parent_components(
    target: Path,
) -> list[tuple[Path, os.stat_result]]:
    """Reject linked, reparse-backed, or non-directory lexical parents."""
    anchor = target.anchor
    if not anchor:
        raise AttestationError(f"attestation path is not absolute: {target}")

    current = Path(anchor)
    anchor_info = _lstat(current, role="parent")
    if not stat.S_ISDIR(anchor_info.st_mode):
        raise AttestationError(
            f"attested path has a non-directory parent: {current}"
        )
    parents = [(current, anchor_info)]
    components = target.parts[1:-1]
    for component in components:
        current /= component
        info = _lstat(current, role="parent")
        if not stat.S_ISDIR(info.st_mode):
            raise AttestationError(
                f"attested path has a non-directory parent: {current}"
            )
        parents.append((current, info))
    return parents


def _same_identity(first: os.stat_result, second: os.stat_result) -> bool:
    """Compare the stable identity exposed by stat/fstat on Windows and POSIX."""
    return (
        first.st_dev == second.st_dev
        and first.st_ino == second.st_ino
        and stat.S_IFMT(first.st_mode) == stat.S_IFMT(second.st_mode)
    )


def _assert_parent_components(
    target: Path,
    expected: list[tuple[Path, os.stat_result]],
) -> None:
    observed = _validate_parent_components(target)
    if len(expected) != len(observed) or any(
        expected_path != observed_path
        or not _same_identity(expected_info, observed_info)
        for (expected_path, expected_info), (observed_path, observed_info) in zip(
            expected, observed
        )
    ):
        raise AttestationError(
            f"attested path parent changed while it was read: {target}"
        )


def _same_snapshot(first: os.stat_result, second: os.stat_result) -> bool:
    """Require identity and mutation-sensitive metadata to remain unchanged."""
    if not _same_identity(first, second):
        return False
    # Windows may expose a stale pathname ctime until the first handle is
    # opened, so ctime is checked descriptor-to-descriptor below instead.
    fields = ("st_mode", "st_nlink", "st_size", "st_mtime_ns")
    return all(
        getattr(first, field, None) == getattr(second, field, None)
        for field in fields
    )


def _same_descriptor_snapshot(
    first: os.stat_result, second: os.stat_result
) -> bool:
    return _same_snapshot(first, second) and (
        getattr(first, "st_ctime_ns", None)
        == getattr(second, "st_ctime_ns", None)
    )


def _regular_lstat(path: Path, *, role: str = "file") -> os.stat_result:
    info = _lstat(path, role=role)
    if not stat.S_ISREG(info.st_mode):
        raise AttestationError(f"attested {role} is not a regular file: {path}")
    return info


def _directory_lstat(path: Path, *, role: str = "directory") -> os.stat_result:
    info = _lstat(path, role=role)
    if not stat.S_ISDIR(info.st_mode):
        raise AttestationError(f"attested {role} is not a directory: {path}")
    return info


def _open_flags() -> int:
    flags = os.O_RDONLY
    # O_NOFOLLOW closes the final-component race on platforms that support it.
    # The lstat/fstat identity checks below provide the cross-platform fallback.
    for name in ("O_BINARY", "O_CLOEXEC", "O_NOINHERIT", "O_NOFOLLOW"):
        flags |= getattr(os, name, 0)
    return flags


def _consume_regular_file(
    path: Path,
    digest: _CopyableDigest,
    *,
    consume_size: Callable[[int], None] | None = None,
) -> os.stat_result:
    """Read a stable regular file through a checked low-level descriptor."""
    parents = _validate_parent_components(path)
    before = _regular_lstat(path)

    try:
        descriptor = os.open(path, _open_flags())
    except OSError as exc:
        raise AttestationError(f"cannot open attested file {path}: {exc}") from exc

    try:
        opened = os.fstat(descriptor)
        if _is_link_or_reparse(opened) or not stat.S_ISREG(opened.st_mode):
            raise AttestationError(
                f"opened attested path is not a regular non-linked file: {path}"
            )
        if not _same_snapshot(before, opened):
            raise AttestationError(f"attested file changed while it was opened: {path}")

        if consume_size is not None:
            consume_size(opened.st_size)
        verification_digest = digest.copy()
        while True:
            chunk = os.read(descriptor, _CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
        first_pass_digest = digest.digest()

        after_descriptor = os.fstat(descriptor)
        after_path = _regular_lstat(path)
        _assert_parent_components(path, parents)
        if not (
            _same_descriptor_snapshot(opened, after_descriptor)
            and _same_snapshot(opened, after_path)
        ):
            raise AttestationError(f"attested file changed while it was read: {path}")

        # Some filesystems can return an unchanged stat snapshot after a rapid
        # same-size rewrite. Re-read through the already checked descriptor so
        # content stability does not depend solely on timestamp visibility.
        os.lseek(descriptor, 0, os.SEEK_SET)
        while True:
            chunk = os.read(descriptor, _CHUNK_SIZE)
            if not chunk:
                break
            verification_digest.update(chunk)

        verified_descriptor = os.fstat(descriptor)
        verified_path = _regular_lstat(path)
        _assert_parent_components(path, parents)
        if not (
            verification_digest.digest() == first_pass_digest
            and _same_descriptor_snapshot(opened, verified_descriptor)
            and _same_snapshot(opened, verified_path)
        ):
            raise AttestationError(f"attested file changed while it was read: {path}")
        return opened
    except AttestationError:
        raise
    except OSError as exc:
        raise AttestationError(f"cannot read attested file {path}: {exc}") from exc
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def regular_file_sha256(path: str | Path) -> str:
    """Hash one stable regular file with no linked or reparse-backed component."""
    target = _absolute_path(path)
    digest = hashlib.sha256()
    _consume_regular_file(target, digest)
    return digest.hexdigest()


def _relative_bytes(path: Path, root: Path) -> bytes:
    try:
        return path.relative_to(root).as_posix().encode("utf-8")
    except (UnicodeError, ValueError) as exc:
        raise AttestationError(
            f"cannot represent attested tree member {path}: {exc}"
        ) from exc


def _assert_snapshot(
    expected: os.stat_result,
    observed: os.stat_result,
    *,
    path: Path,
) -> None:
    if not _same_snapshot(expected, observed):
        raise AttestationError(f"attested tree member changed during traversal: {path}")


def regular_tree_sha256(root: str | Path) -> str:
    """Hash a stable tree containing only real directories and regular files."""
    tree = _absolute_path(root)
    tree_parents = _validate_parent_components(tree)
    root_info = _directory_lstat(tree, role="tree root")

    digest = hashlib.sha256()
    pending: list[tuple[Path, os.stat_result]] = [(tree, root_info)]
    try:
        while pending:
            directory, expected_directory = pending.pop()
            before_directory = _directory_lstat(directory)
            _assert_snapshot(
                expected_directory,
                before_directory,
                path=directory,
            )
            _validate_parent_components(directory)

            with os.scandir(directory) as iterator:
                entry_names = sorted(entry.name for entry in iterator)

            after_scan = _directory_lstat(directory)
            _assert_snapshot(before_directory, after_scan, path=directory)

            child_directories: list[tuple[Path, os.stat_result]] = []
            files: list[tuple[Path, os.stat_result]] = []
            for name in entry_names:
                path = directory / name
                entry_info = _lstat(path, role="tree member")
                if stat.S_ISDIR(entry_info.st_mode):
                    child_directories.append((path, entry_info))
                elif stat.S_ISREG(entry_info.st_mode):
                    files.append((path, entry_info))
                else:
                    raise AttestationError(
                        f"attested tree contains a special entry: {path}"
                    )

            after_classification = _directory_lstat(directory)
            _assert_snapshot(before_directory, after_classification, path=directory)

            for path, expected_child in child_directories:
                current_directory = _directory_lstat(directory)
                _assert_snapshot(before_directory, current_directory, path=directory)
                child_info = _directory_lstat(path)
                _assert_snapshot(expected_child, child_info, path=path)

                relative = _relative_bytes(path, tree)
                digest.update(b"D\0")
                digest.update(len(relative).to_bytes(8, "big"))
                digest.update(relative)

            for path, expected_file in files:
                current_directory = _directory_lstat(directory)
                _assert_snapshot(before_directory, current_directory, path=directory)
                file_info = _regular_lstat(path)
                _assert_snapshot(expected_file, file_info, path=path)

                relative = _relative_bytes(path, tree)
                digest.update(b"F\0")
                digest.update(len(relative).to_bytes(8, "big"))
                digest.update(relative)
                _consume_regular_file(
                    path,
                    digest,
                    consume_size=lambda size: digest.update(
                        size.to_bytes(8, "big")
                    ),
                )
                current_directory = _directory_lstat(directory)
                _assert_snapshot(before_directory, current_directory, path=directory)

            after_directory = _directory_lstat(directory)
            _assert_snapshot(before_directory, after_directory, path=directory)
            pending.extend(reversed(child_directories))
        _assert_parent_components(tree, tree_parents)
    except AttestationError:
        raise
    except OSError as exc:
        raise AttestationError(f"cannot hash attested tree {tree}: {exc}") from exc
    return digest.hexdigest()
