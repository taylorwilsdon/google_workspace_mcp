"""Tests for open_validated_file, which binds the path policy to the opened file."""

import os
from pathlib import Path

import pytest

import core.utils
from core.utils import NotARegularFileError, open_validated_file
from tests.conftest import FileRace


needs_descriptor_paths = pytest.mark.skipif(
    not core.utils._DESCRIPTOR_PATHS, reason="needs a descriptor path lookup"
)


def test_reads_file_inside_allowed_dir(file_race: FileRace) -> None:
    path = file_race.allowed / "note.txt"
    path.write_bytes(b"inside")

    with open_validated_file(str(path)) as handle:
        assert handle.read() == b"inside"
        assert handle.name == str(path.resolve())


def test_follows_link_between_allowed_files(file_race: FileRace) -> None:
    target = file_race.allowed / "target.csv"
    target.write_bytes(b"inside")
    link = file_race.allowed / "link.txt"
    link.symlink_to(target)

    with open_validated_file(str(link)) as handle:
        assert handle.read() == b"inside"
        assert handle.name == str(target.resolve())


def test_refuses_final_component_swapped_for_outside_link(
    file_race: FileRace,
) -> None:
    path = file_race.link_out("note.txt")

    with pytest.raises((OSError, ValueError)):
        open_validated_file(str(path))
    assert path.is_symlink()


def test_refuses_final_component_swapped_for_allowed_link(
    file_race: FileRace,
) -> None:
    other = file_race.allowed / "other.txt"
    other.write_bytes(b"other")
    path = file_race.allowed / "note.txt"
    path.write_bytes(b"inside")

    def swap() -> None:
        path.unlink()
        path.symlink_to(other)

    file_race.once_validated(swap)

    with pytest.raises(OSError):
        open_validated_file(str(path))


@needs_descriptor_paths
def test_refuses_intermediate_directory_swapped_for_outside_link(
    file_race: FileRace,
) -> None:
    folder = file_race.allowed / "sub"
    folder.mkdir()
    (folder / "note.txt").write_bytes(b"inside")
    (file_race.outside / "note.txt").write_bytes(b"OUTSIDE-SECRET")

    def swap() -> None:
        folder.rename(file_race.allowed / "moved")
        folder.symlink_to(file_race.outside)

    file_race.once_validated(swap)

    with pytest.raises(ValueError, match="outside permitted directories"):
        open_validated_file(str(folder / "note.txt"))
    assert folder.is_symlink()


def test_refuses_directory(file_race: FileRace) -> None:
    with pytest.raises(NotARegularFileError):
        open_validated_file(str(file_race.allowed))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_refuses_fifo_without_blocking(file_race: FileRace) -> None:
    fifo = file_race.allowed / "pipe"
    os.mkfifo(fifo)

    with pytest.raises(NotARegularFileError):
        open_validated_file(str(fifo))


def test_reports_directory_the_platform_cannot_open(
    file_race: FileRace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(path: str, flags: int) -> int:
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(os, "open", deny)

    with pytest.raises(NotARegularFileError):
        open_validated_file(str(file_race.allowed))


@needs_descriptor_paths
def test_fails_closed_when_descriptor_path_is_unknown(
    file_race: FileRace, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = file_race.allowed / "note.txt"
    path.write_bytes(b"inside")
    closed: list[int] = []
    close = os.close

    def no_path(fd: int) -> str:
        raise OSError("no descriptor path")

    def record_close(fd: int) -> None:
        closed.append(fd)
        close(fd)

    monkeypatch.setattr(core.utils, "_descriptor_path", no_path)
    monkeypatch.setattr(os, "close", record_close)

    with pytest.raises(OSError, match="no descriptor path"):
        open_validated_file(str(path))
    assert len(closed) == 1


@needs_descriptor_paths
def test_descriptor_path_is_the_real_path(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_bytes(b"x")
    link = tmp_path / "link.txt"
    link.symlink_to(target)

    fd = os.open(link, os.O_RDONLY)
    try:
        assert core.utils._descriptor_path(fd) == str(target.resolve())
    finally:
        os.close(fd)


@needs_descriptor_paths
def test_reads_through_differently_cased_allowed_dir(
    file_race: FileRace, monkeypatch: pytest.MonkeyPatch
) -> None:
    shouted = Path(str(file_race.allowed).upper())
    if not shouted.exists():
        pytest.skip("case-sensitive volume")
    (file_race.allowed / "note.txt").write_bytes(b"inside")
    monkeypatch.setenv("ALLOWED_FILE_DIRS", str(shouted))

    with open_validated_file(str(shouted / "note.txt")) as handle:
        assert handle.read() == b"inside"


def test_skips_descriptor_check_where_the_platform_has_none(
    file_race: FileRace, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = file_race.allowed / "note.txt"
    path.write_bytes(b"inside")
    monkeypatch.setattr(core.utils, "_DESCRIPTOR_PATHS", False)
    monkeypatch.setattr(core.utils, "_descriptor_path", None)

    with open_validated_file(str(path)) as handle:
        assert handle.read() == b"inside"
    with pytest.raises(NotARegularFileError):
        open_validated_file(str(file_race.allowed))
