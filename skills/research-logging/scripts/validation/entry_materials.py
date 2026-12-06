"""Path policy for entry-owned material directories and their symlinks."""

from __future__ import annotations

import os
from pathlib import Path

from research_log_entry_identity import parse_entry_directory_name

ENTRY_MATERIAL_DIRECTORY_NAMES = frozenset({"data", "images"})


class EntryMaterialPathError(ValueError):
    """An entry path crosses an unsupported or unavailable symlink."""

    def __init__(self, path: Path, reason: str):
        super().__init__(f"{reason}: {path}")
        self.path = path
        self.reason = reason


def validate_entry_path_symlinks(path: Path, entry_root: Path) -> Path:
    """Validate symlinks in one lexical entry-relative path and return its target.

    The exact entry-local ``data`` and ``images`` directory components may be
    directory symlinks. They remain first-class entry roots. No later or other
    symlink component is permitted.
    """

    root = entry_root.absolute()
    target = path.absolute()
    try:
        parts = target.relative_to(root).parts
    except ValueError as error:
        raise EntryMaterialPathError(path, "outside_entry") from error
    if any(part in {"", ".", ".."} for part in parts):
        raise EntryMaterialPathError(path, "aliased")
    current = root
    for index, part in enumerate(parts):
        current /= part
        if not current.is_symlink():
            continue
        if index == 0 and part in ENTRY_MATERIAL_DIRECTORY_NAMES and current.is_dir():
            continue
        reason = "unavailable_material_root" if index == 0 else "symlink"
        raise EntryMaterialPathError(path, reason)
    return target.resolve()


def owning_git_project(path: Path) -> Path | None:
    """Find the nearest Git checkout or worktree containing a resolved path."""

    for candidate in (path, *path.parents):
        marker = candidate / ".git"
        if not marker.is_symlink() and (marker.is_file() or marker.is_dir()):
            return candidate
    return None


def validate_local_path_symlinks(
    path: Path, entry_root: Path, *, project_root: Path | None = None
) -> Path:
    """Resolve one local path after rejecting unsupported lexical symlinks.

    Exact ``data`` and ``images`` roots of maintained entries may be directory
    symlinks, including when another entry consumes their material. A shared
    ancestor alias is allowed only when its canonical target contains both the
    entry root and the requested target. When given the owning project root,
    also allow links whose parent directory is inside that project.
    """

    root = entry_root.resolve()
    target = path.absolute()
    canonical_target = target.resolve()
    current = Path(target.anchor)
    for part in target.parts[1:]:
        current /= part
        if part in {"", ".", ".."} or not current.is_symlink():
            continue
        try:
            relative = current.absolute().relative_to(root.absolute())
        except ValueError:
            relative = None
        if (
            relative is not None
            and len(relative.parts) == 1
            and relative.name in ENTRY_MATERIAL_DIRECTORY_NAMES
            and current.is_dir()
        ):
            continue
        if _is_maintained_entry_material_link(current):
            continue
        if project_root is not None and current.parent.resolve().is_relative_to(
            project_root
        ):
            continue
        canonical_component = current.resolve()
        if _within(root, canonical_component) and _within(
            canonical_target, canonical_component
        ):
            continue
        raise EntryMaterialPathError(path, "symlink")
    return canonical_target


def _is_maintained_entry_material_link(path: Path) -> bool:
    """Recognize the exact material root of a regular maintained entry."""

    entry = Path(os.path.abspath(path.parent))
    entries = entry.parent
    log = entries.parent
    summary = log.parent / f"{log.name}.md"
    return (
        path.name in ENTRY_MATERIAL_DIRECTORY_NAMES
        and path.is_dir()
        and not entry.is_symlink()
        and parse_entry_directory_name(entry.name) is not None
        and entries.name == "entries"
        and entries.is_dir()
        and not entries.is_symlink()
        and summary.is_file()
        and not summary.is_symlink()
    )


def uses_maintained_entry_material_link(path: Path) -> bool:
    """Return whether a path crosses an exact maintained entry material link."""

    return any(
        component.is_symlink() and _is_maintained_entry_material_link(component)
        for component in (path, *path.parents)
        if component.name in ENTRY_MATERIAL_DIRECTORY_NAMES
    )


def linked_project_material_path(
    canonical: Path, entry_root: Path, project_root: Path
) -> Path | None:
    """Recover a unique project locator through this log's material-root links.

    Inspect only sibling entry metadata, never material contents or other logs.
    Preserve a material link's project-local storage spelling across relocation;
    an absolute external link instead uses the maintained entry's logical root.
    Nested material symlinks and ambiguous project locators remain invalid.
    """

    entries = entry_root.parent
    if entries.name != "entries" or entries.is_symlink() or not entries.is_dir():
        return None
    aliases: set[Path] = set()
    for entry in entries.iterdir():
        for name in ENTRY_MATERIAL_DIRECTORY_NAMES:
            link = entry / name
            if not link.is_symlink() or not _is_maintained_entry_material_link(link):
                continue
            try:
                member = canonical.relative_to(link.resolve())
            except ValueError:
                continue
            validate_entry_path_symlinks(link / member, entry)
            storage = Path(os.path.abspath(link.parent / os.readlink(link)))
            if not storage.is_relative_to(project_root):
                storage = link
            alias = storage / member
            if alias.is_relative_to(project_root):
                aliases.add(alias)
    if len(aliases) > 1:
        raise EntryMaterialPathError(canonical, "ambiguous_material_alias")
    return next(iter(aliases), None)


def is_entry_material_path(path: Path, entry_root: Path) -> bool:
    """Return whether a lexical path belongs to entry-local data or images."""

    root = entry_root.absolute()
    target = path.absolute()
    try:
        parts = target.relative_to(root).parts
    except ValueError:
        return False
    if not parts or parts[0] not in ENTRY_MATERIAL_DIRECTORY_NAMES:
        return False
    validate_entry_path_symlinks(target, root)
    return True


def is_entry_material_root(path: Path, entry_root: Path) -> bool:
    """Return whether a path identifies the exact entry data or images root."""

    root = Path(os.path.abspath(entry_root))
    target = Path(os.path.abspath(path))
    material_roots = tuple(root / name for name in ENTRY_MATERIAL_DIRECTORY_NAMES)
    if target in material_roots:
        return True
    try:
        canonical_target = target.resolve()
        return any(
            canonical_target == material_root.resolve()
            for material_root in material_roots
        )
    except OSError:
        return False


def entry_material_roots(entry_root: Path) -> tuple[Path, ...]:
    """Return canonical roots whose files are owned by one entry."""

    root = entry_root.resolve()
    roots = [root]
    for name in sorted(ENTRY_MATERIAL_DIRECTORY_NAMES):
        lexical = root / name
        if not lexical.is_symlink():
            continue
        canonical = validate_entry_path_symlinks(lexical, root)
        if not canonical.is_dir():
            raise EntryMaterialPathError(lexical, "unavailable_material_root")
        roots.append(canonical)
    return tuple(roots)


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True
