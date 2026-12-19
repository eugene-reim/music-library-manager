from pathlib import Path

from catalog_core import sha256_file
from file_ops import safe_move
from library_contract import build_library_path, validate_library_path
from tag_writer import write_tags


class LibraryImportError(RuntimeError):
    pass


def _exists(path):
    return path.exists() or path.is_symlink()


def _destination_for(library_root, relative_path, digest):
    candidate = library_root / relative_path
    if not _exists(candidate):
        return candidate
    relative = Path(relative_path)
    tag = digest[:8] if digest else "copy"
    candidate = relative.parent / f"{relative.stem}-{tag}{relative.suffix}"
    if not _exists(library_root / candidate):
        return library_root / candidate
    index = 2
    while True:
        candidate = relative.parent / f"{relative.stem}-{tag}-{index}{relative.suffix}"
        if not _exists(library_root / candidate):
            return library_root / candidate
        index += 1


def import_to_library(source, meta, library_root, before_move=None):
    source = Path(source)
    library_root = Path(library_root)
    if not source.is_file():
        raise LibraryImportError("source file is missing")
    suffix = source.suffix.lower()
    relative_path = build_library_path(meta, suffix)
    validate_library_path(relative_path, meta, suffix)
    try:
        write_tags(source, meta)
    except Exception as error:
        raise LibraryImportError(f"tag write failed: {type(error).__name__}: {error}") from error
    library_root.mkdir(parents=True, exist_ok=True)
    root_resolved = library_root.resolve()
    digest = sha256_file(source) if _exists(library_root / relative_path) else None
    for _ in range(100):
        destination = _destination_for(library_root, relative_path, digest)
        if not destination.parent.resolve(strict=False).is_relative_to(root_resolved):
            raise LibraryImportError("library path escapes the library root")
        created_dirs = []
        parent = destination.parent
        while parent != root_resolved and not parent.exists():
            created_dirs.append(parent)
            parent = parent.parent
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.parent.resolve().is_relative_to(root_resolved):
            _remove_empty_dirs(created_dirs)
            raise LibraryImportError("library path escapes the library root")
        if before_move is not None:
            try:
                before_move(source, destination, "library", None)
            except Exception as error:
                _remove_empty_dirs(created_dirs)
                raise LibraryImportError(f"move intent failed: {type(error).__name__}: {error}") from error
        try:
            safe_move(source, destination)
            return destination
        except FileExistsError:
            _remove_empty_dirs(created_dirs)
            digest = digest or sha256_file(source)
            continue
        except Exception as error:
            _remove_empty_dirs(created_dirs)
            raise LibraryImportError(f"move failed: {type(error).__name__}: {error}") from error
    raise LibraryImportError("could not choose a unique library destination")


def _remove_empty_dirs(directories):
    for directory in directories:
        try:
            directory.rmdir()
        except OSError:
            pass
