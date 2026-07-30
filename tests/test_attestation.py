"""Security regressions for host-owned content attestations."""

import hashlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from sseval import attestation


def _symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks unavailable on this platform: {exc}")


def test_regular_file_hashes_stable_bytes(tmp_path):
    target = tmp_path / "artifact.json"
    content = b'{"verified":true}\n'
    target.write_bytes(content)

    assert attestation.regular_file_sha256(target) == hashlib.sha256(
        content
    ).hexdigest()


def test_regular_file_rejects_final_symlink(tmp_path):
    outside = tmp_path / "outside.log"
    outside.write_text("foreign\n", encoding="utf-8")
    link = tmp_path / "host.log"
    _symlink_or_skip(link, outside)

    with pytest.raises(attestation.AttestationError, match="link or reparse"):
        attestation.regular_file_sha256(link)


def test_regular_file_rejects_linked_parent_before_resolution(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "host.log").write_text("foreign\n", encoding="utf-8")
    linked_parent = tmp_path / "linked-parent"
    _symlink_or_skip(linked_parent, outside, directory=True)

    with pytest.raises(attestation.AttestationError, match="parent.*link or reparse"):
        attestation.regular_file_sha256(linked_parent / "host.log")


def test_regular_tree_rejects_linked_root_before_resolution(tmp_path):
    real_tree = tmp_path / "real"
    real_tree.mkdir()
    (real_tree / "candidate.py").write_text("VALUE = 1\n", encoding="utf-8")
    linked_root = tmp_path / "workspace"
    _symlink_or_skip(linked_root, real_tree, directory=True)

    with pytest.raises(attestation.AttestationError, match="link or reparse"):
        attestation.regular_tree_sha256(linked_root)


def test_regular_tree_rejects_linked_member(tmp_path):
    tree = tmp_path / "workspace"
    tree.mkdir()
    outside = tmp_path / "foreign.py"
    outside.write_text("SECRET = True\n", encoding="utf-8")
    _symlink_or_skip(tree / "candidate.py", outside)

    with pytest.raises(attestation.AttestationError, match="link or reparse"):
        attestation.regular_tree_sha256(tree)


def test_reparse_attribute_is_rejected_without_path_is_junction():
    reparse_info = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o600,
        st_file_attributes=0x0400,
    )

    assert attestation._is_link_or_reparse(reparse_info)


def test_regular_tree_rejects_reparse_root_from_lstat(tmp_path, monkeypatch):
    tree = tmp_path / "workspace"
    tree.mkdir()
    real_lstat = os.lstat

    def marked_lstat(path):
        info = real_lstat(path)
        if Path(path) == tree:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_file_attributes=0x0400,
            )
        return info

    monkeypatch.setattr(attestation.os, "lstat", marked_lstat)

    with pytest.raises(attestation.AttestationError, match="tree root.*reparse"):
        attestation.regular_tree_sha256(tree)


def test_regular_file_rejects_reparse_parent_from_lstat(tmp_path, monkeypatch):
    parent = tmp_path / "workspace"
    parent.mkdir()
    target = parent / "host.log"
    target.write_text("content\n", encoding="utf-8")
    real_lstat = os.lstat

    def marked_lstat(path):
        info = real_lstat(path)
        if Path(path) == parent:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_file_attributes=0x0400,
            )
        return info

    monkeypatch.setattr(attestation.os, "lstat", marked_lstat)

    with pytest.raises(attestation.AttestationError, match="parent.*reparse"):
        attestation.regular_file_sha256(target)


def test_regular_file_rejects_replacement_between_lstat_and_open(
    tmp_path, monkeypatch
):
    target = tmp_path / "host.log"
    target.write_text("expected\n", encoding="utf-8")
    replacement = tmp_path / "replacement.log"
    replacement.write_text("foreign\n", encoding="utf-8")
    displaced = tmp_path / "displaced.log"
    real_open = os.open
    swapped = False

    def swapping_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if Path(path) == target and not swapped:
            swapped = True
            target.replace(displaced)
            replacement.replace(target)
        if dir_fd is None:
            return real_open(path, flags, mode)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(attestation.os, "open", swapping_open)

    with pytest.raises(attestation.AttestationError, match="changed while it was opened"):
        attestation.regular_file_sha256(target)


def test_regular_file_rejects_regular_parent_replacement(tmp_path, monkeypatch):
    parent = tmp_path / "workspace"
    parent.mkdir()
    target = parent / "host.log"
    target.write_text("expected\n", encoding="utf-8")
    foreign_parent = tmp_path / "foreign-workspace"
    foreign_parent.mkdir()
    os.link(target, foreign_parent / target.name)
    displaced_parent = tmp_path / "displaced-workspace"
    real_open = os.open
    swapped = False

    def swapping_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if Path(path) == target and not swapped:
            swapped = True
            parent.replace(displaced_parent)
            foreign_parent.replace(parent)
        if dir_fd is None:
            return real_open(path, flags, mode)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(attestation.os, "open", swapping_open)

    with pytest.raises(attestation.AttestationError, match="parent changed"):
        attestation.regular_file_sha256(target)


def test_regular_tree_rejects_member_mutation_during_read(
    tmp_path, monkeypatch
):
    tree = tmp_path / "workspace"
    tree.mkdir()
    target = tree / "candidate.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    real_read = os.read
    mutated = False

    def swapping_read(descriptor, size):
        nonlocal mutated
        chunk = real_read(descriptor, size)
        if chunk and not mutated:
            mutated = True
            target.write_text("VALUE = 2\n", encoding="utf-8")
        return chunk

    monkeypatch.setattr(attestation.os, "read", swapping_read)
    # Model filesystems that do not expose a metadata change for a rapid
    # same-size rewrite (observed under WSL).
    monkeypatch.setattr(attestation, "_same_snapshot", lambda _first, _second: True)
    monkeypatch.setattr(
        attestation,
        "_same_descriptor_snapshot",
        lambda _first, _second: True,
    )

    with pytest.raises(attestation.AttestationError, match="changed while it was read"):
        attestation.regular_tree_sha256(tree)
