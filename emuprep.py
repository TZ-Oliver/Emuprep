#!/usr/bin/env python3
"""
emuprep — ROM organizer for disc-based consoles (PS1, Saturn, etc.)

Phases:
  1. Extract all archives (ZIP, RAR, 7z, TAR, GZ, …) — recursive passes
  2. Flatten directory structure (pull everything into the root folder)
  3. Convert disc images (CUE/BIN, MDS/MDF, CCD/IMG, GDI, ISO) → CHD via chdman
  4. Hide CHD files (dot-prefix on Linux/macOS; +H attribute on Windows)
  5. Write standardized M3U playlists, one per game, multi-disc aware

Requirements:
  chdman  — from MAME  <https://www.mamedev.org/>   (CHD conversion)
  7z/7za  — 7-Zip CLI  (optional, enables RAR/7z/CBR/CB7 extraction)
"""

from __future__ import annotations

import argparse
import bz2
import gzip
import lzma
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath

PLATFORM = platform.system()   # 'Linux', 'Windows', 'Darwin'
IS_WIN   = PLATFORM == 'Windows'

ARCHIVE_EXTS = frozenset({
    '.zip', '.rar', '.7z',
    '.tar', '.gz', '.bz2', '.xz',
    '.tgz', '.tbz2', '.tbz', '.txz',
    '.cb7', '.cbz', '.cbr',
})

# Disc-image "entry-point" extensions chdman accepts with createcd
DISC_META_EXTS = ('.cue', '.mds', '.ccd', '.gdi', '.iso')
CLONECD_SIDECARS = ('.img', '.sub')
TEMP_PREFIX = '.emuprep-'


# ── Utilities ──────────────────────────────────────────────────────────────────

def find_tool(*names: str) -> str | None:
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def log(msg: str, depth: int = 0):
    print('  ' * depth + msg)


def all_files(folder: Path) -> list[Path]:
    return sorted(f for f in folder.iterdir() if f.is_file() and not f.is_symlink())


def all_user_files_recursive(folder: Path) -> list[Path]:
    files = []
    for path in folder.rglob('*'):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            rel_parts = path.relative_to(folder).parts
        except ValueError:
            continue
        if any(part.startswith(TEMP_PREFIX) for part in rel_parts):
            continue
        files.append(path)
    return sorted(files)


def is_archive(path: Path) -> bool:
    low = path.name.lower()
    if any(low.endswith(e) for e in ('.tar.gz', '.tar.bz2', '.tar.xz')):
        return True
    return path.suffix.lower() in ARCHIVE_EXTS


def temp_path_next_to(path: Path, suffix: str) -> Path:
    return path.with_name(f'{TEMP_PREFIX}{path.stem}{suffix}')


def hidden_chd_path(path: Path) -> Path:
    return path if IS_WIN or path.name.startswith('.') else path.with_name('.' + path.name)


def available_hidden_chd_path(path: Path) -> Path:
    dest = hidden_chd_path(path)
    if dest == path or not dest.exists():
        return dest
    i = 1
    while True:
        candidate = path.parent / f'.{path.stem}_{i}{path.suffix}'
        if not candidate.exists():
            return candidate
        i += 1


def existing_chd_for_source(src: Path) -> Path | None:
    visible = src.with_suffix('.chd')
    hidden = hidden_chd_path(visible)
    if visible.exists():
        return visible
    if hidden != visible and hidden.exists():
        return hidden
    return None


def collect_chds(folder: Path) -> list[Path]:
    return sorted(f for f in all_files(folder) if f.suffix.lower() == '.chd')


# ── Extraction ─────────────────────────────────────────────────────────────────

def _unsafe_archive_name(name: str) -> bool:
    normalized = name.replace('\\', '/')
    posix = PurePosixPath(normalized)
    windows = PureWindowsPath(name)
    return (
        not normalized
        or posix.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or any(part == '..' for part in posix.parts)
    )


def _ensure_inside(root: Path, target: Path):
    root_resolved = root.resolve()
    target_resolved = target.resolve(strict=False)
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError as e:
        raise ValueError(f'unsafe archive path escapes destination: {target}') from e


def _path_is_inside(root: Path, target: Path) -> bool:
    try:
        _ensure_inside(root, target)
        return True
    except ValueError:
        return False


def _safe_extract_path(dest: Path, name: str) -> Path:
    if _unsafe_archive_name(name):
        raise ValueError(f'unsafe archive member path: {name!r}')
    target = dest / name.replace('\\', '/')
    _ensure_inside(dest, target)
    return target


def _validate_extracted_tree(root: Path):
    for path in root.rglob('*'):
        _ensure_inside(root, path)
        if path.is_symlink():
            raise ValueError(f'archive created unsupported symlink: {path.name}')


def _extract_7z(archive: Path, dest: Path, tool: str) -> tuple[bool, str]:
    r = subprocess.run(
        [tool, 'x', str(archive), f'-o{dest}', '-y'],
        capture_output=True, text=True
    )
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip()
    try:
        _validate_extracted_tree(dest)
        return True, ''
    except Exception as e:
        return False, str(e)


def _extract_zip(archive: Path, dest: Path) -> tuple[bool, str]:
    try:
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                _safe_extract_path(dest, info.filename)
                mode = (info.external_attr >> 16) & 0o777777
                if stat.S_ISLNK(mode):
                    raise ValueError(f'unsupported symlink in archive: {info.filename!r}')
            z.extractall(dest)
        return True, ''
    except Exception as e:
        return False, str(e)


def _extract_tar(archive: Path, dest: Path) -> tuple[bool, str]:
    try:
        with tarfile.open(archive, 'r:*') as t:
            for member in t.getmembers():
                _safe_extract_path(dest, member.name)
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError(f'unsupported special file in archive: {member.name!r}')
            t.extractall(dest)
        return True, ''
    except Exception as e:
        return False, str(e)


def _extract_compressed_single(archive: Path, dest: Path, opener) -> tuple[bool, str]:
    """Decompress a bare single-file stream (e.g. game.bin.gz)."""
    out = _safe_extract_path(dest, archive.stem)
    try:
        with opener(archive, 'rb') as src, open(out, 'wb') as dst:
            shutil.copyfileobj(src, dst)
        return True, ''
    except Exception as e:
        return False, str(e)


def extract_archive(archive: Path, dest: Path, tool_7z: str | None) -> tuple[bool, str]:
    dest.mkdir(parents=True, exist_ok=True)
    low = archive.name.lower()

    if low.endswith('.zip') or low.endswith('.cbz'):
        return _extract_zip(archive, dest)
    if any(low.endswith(e) for e in ('.tar', '.tar.gz', '.tgz',
                                      '.tar.bz2', '.tbz2', '.tbz',
                                      '.tar.xz', '.txz')):
        return _extract_tar(archive, dest)
    if low.endswith('.gz'):
        return _extract_compressed_single(archive, dest, gzip.open)
    if low.endswith('.bz2'):
        return _extract_compressed_single(archive, dest, bz2.open)
    if low.endswith('.xz'):
        return _extract_compressed_single(archive, dest, lzma.open)
    if tool_7z:
        return _extract_7z(archive, dest, tool_7z)

    return False, f"no handler for '{archive.suffix}' (install 7z for broader support)"


# ── Flattening ─────────────────────────────────────────────────────────────────

_CUE_FILE_RE = re.compile(
    r'^(\s*FILE\s+)(?:"([^"]+)"|(\S+))(\s+.+)$',
    re.IGNORECASE
)


def safe_move(src: Path, dest_dir: Path) -> Path:
    dest = dest_dir / src.name
    if dest.exists() and dest.resolve() == src.resolve():
        return dest
    if dest.exists() and dest.resolve() != src.resolve():
        i = 1
        while dest.exists():
            dest = dest_dir / f"{src.stem}_{i}{src.suffix}"
            i += 1
    shutil.move(str(src), str(dest))
    return dest


def _cue_reference_path(cue: Path, ref: str) -> Path:
    ref_path = Path(ref.replace('\\', '/'))
    if ref_path.is_absolute():
        return ref_path.resolve(strict=False)
    return (cue.parent / ref_path).resolve(strict=False)


def _format_cue_file_arg(filename: str, was_quoted: bool) -> str:
    if was_quoted or re.search(r'\s', filename):
        return f'"{filename}"'
    return filename


def _rewrite_cue_references(cue: Path, original_cue: Path, moved: dict[Path, Path]):
    try:
        lines = cue.read_text(encoding='utf-8', errors='replace').splitlines(keepends=True)
    except OSError:
        return

    changed = False
    rewritten: list[str] = []

    for line in lines:
        stripped = line.rstrip('\r\n')
        newline = line[len(stripped):]
        m = _CUE_FILE_RE.match(stripped)
        if not m:
            rewritten.append(line)
            continue

        ref = m.group(2) or m.group(3)
        moved_ref = moved.get(_cue_reference_path(original_cue, ref))
        if not moved_ref:
            rewritten.append(line)
            continue

        new_arg = _format_cue_file_arg(moved_ref.name, was_quoted=bool(m.group(2)))
        rewritten.append(f'{m.group(1)}{new_arg}{m.group(4)}{newline}')
        changed = True

    if changed:
        with open(cue, 'w', encoding='utf-8', newline='') as f:
            f.write(''.join(rewritten))


def _rewrite_gdi_references(gdi: Path, original_gdi: Path, moved: dict[Path, Path]):
    try:
        lines = gdi.read_text(encoding='utf-8', errors='replace').splitlines(keepends=True)
    except OSError:
        return

    changed = False
    rewritten: list[str] = []

    for line in lines:
        stripped = line.rstrip('\r\n')
        newline = line[len(stripped):]
        try:
            parts = shlex.split(stripped, posix=False)
        except ValueError:
            rewritten.append(line)
            continue

        if len(parts) < 5 or not parts[0].isdigit():
            rewritten.append(line)
            continue

        ref = parts[4].strip('"')
        moved_ref = moved.get(_cue_reference_path(original_gdi, ref))
        if not moved_ref:
            rewritten.append(line)
            continue

        parts[4] = _format_cue_file_arg(moved_ref.name, was_quoted=parts[4].startswith('"'))
        rewritten.append(' '.join(parts) + newline)
        changed = True

    if changed:
        with open(gdi, 'w', encoding='utf-8', newline='') as f:
            f.write(''.join(rewritten))


def _rewrite_flattened_metadata(folder: Path, moved: dict[Path, Path]):
    if not moved:
        return

    reverse_moves = {new.resolve(strict=False): old for old, new in moved.items()}
    for meta in all_files(folder):
        original_meta = reverse_moves.get(meta.resolve(strict=False), meta.resolve(strict=False))
        if meta.suffix.lower() == '.cue':
            _rewrite_cue_references(meta, original_meta, moved)
        elif meta.suffix.lower() == '.gdi':
            _rewrite_gdi_references(meta, original_meta, moved)


def flatten(folder: Path):
    """Pull every file in every subdirectory up to folder root, then remove empty dirs."""
    moved: dict[Path, Path] = {}
    files = sorted(
        (
            path for path in folder.rglob('*')
            if path.is_file() and not path.is_symlink() and path.parent != folder
        ),
        key=lambda p: (len(p.parts), str(p).lower()),
    )

    for path in files:
        original = path.resolve(strict=False)
        moved_to = safe_move(path, folder)
        moved[original] = moved_to

    _rewrite_flattened_metadata(folder, moved)

    for d in sorted(folder.rglob('*'), key=lambda p: len(p.parts), reverse=True):
        if d.is_dir():
            try:
                d.rmdir()
            except OSError:
                pass


# ── CHD conversion ─────────────────────────────────────────────────────────────

def _case_insensitive_sibling(path: Path, suffix: str) -> Path | None:
    candidate = path.with_suffix(suffix)
    if candidate.exists():
        return candidate
    stem = path.stem.lower()
    suffix = suffix.lower()
    for sibling in all_files(path.parent):
        if sibling.stem.lower() == stem and sibling.suffix.lower() == suffix:
            return sibling
    return None


def _resolve_sidecar_reference(cue: Path, ref: str) -> Path:
    path = _cue_reference_path(cue, ref)
    if path.exists() or not path.parent.is_dir():
        return path
    for sibling in all_files(path.parent):
        if sibling.name.lower() == path.name.lower():
            return sibling
    return path


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    result: list[Path] = []
    for path in paths:
        key = path.resolve(strict=False)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def sidecar_files(src: Path) -> list[Path]:
    """Return the data files (BIN, MDF, IMG) associated with a disc meta file."""
    ext = src.suffix.lower()
    if ext == '.cue':
        files = []
        try:
            with open(src, errors='replace') as f:
                for line in f:
                    m = re.match(r'\s*FILE\s+(?:"([^"]+)"|(\S+))\s+', line, re.IGNORECASE)
                    if m:
                        files.append(_resolve_sidecar_reference(src, (m.group(1) or m.group(2)).strip()))
        except OSError:
            pass
        return _dedupe_paths(files)
    if ext == '.mds':
        mdf = _case_insensitive_sibling(src, '.mdf')
        return [mdf] if mdf else []
    if ext == '.ccd':
        return [
            sidecar for sidecar in (
                _case_insensitive_sibling(src, suffix) for suffix in CLONECD_SIDECARS
            )
            if sidecar
        ]
    if ext == '.gdi':
        files = []
        try:
            with open(src, errors='replace') as f:
                for line in f:
                    try:
                        parts = shlex.split(line, posix=False)
                    except ValueError:
                        continue
                    if len(parts) >= 5 and parts[0].isdigit():
                        files.append(_resolve_sidecar_reference(src, parts[4].strip('"')))
        except OSError:
            pass
        return _dedupe_paths(files)
    return []   # .iso has no sidecar


def convert_to_chd(src: Path, out: Path, chdman: str) -> tuple[bool, str]:
    tmp = temp_path_next_to(out, '.chd.tmp')
    tmp.unlink(missing_ok=True)
    r = subprocess.run(
        [chdman, 'createcd', '-i', str(src), '-o', str(tmp)],
        capture_output=True, text=True
    )
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        return False, (r.stderr or r.stdout).strip()
    if not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        return False, 'chdman exited successfully but did not create a non-empty CHD'
    tmp.replace(out)
    return True, ''


# ── Hiding ─────────────────────────────────────────────────────────────────────

def hide(path: Path) -> Path:
    if IS_WIN:
        subprocess.run(['attrib', '+h', str(path)], check=False, capture_output=True)
        return path
    if not path.name.startswith('.'):
        new = available_hidden_chd_path(path)
        path.rename(new)
        return new
    return path


# ── Playlist helpers ───────────────────────────────────────────────────────────

_DISC_RE = re.compile(
    r'\s*[\(\[]\s*(?:disc|disk|cd)\s*[-_ ]?\s*(\d+)(?:\s*(?:of|/)\s*\d+)?\s*[\)\]]',
    re.IGNORECASE
)


def strip_disc(stem: str) -> tuple[str, int | None]:
    m = _DISC_RE.search(stem)
    if m:
        base = (stem[:m.start()] + stem[m.end():]).strip()
        return base, int(m.group(1))
    return stem, None


def group_by_game(chd_files: list[Path]) -> dict[str, list[tuple[int | None, Path]]]:
    games: dict[str, list[tuple[int | None, Path]]] = {}
    for chd in chd_files:
        stem = chd.stem.lstrip('.')   # strip leading dot (hidden files)
        base, disc = strip_disc(stem)
        games.setdefault(base, []).append((disc, chd))
    for entries in games.values():
        entries.sort(key=lambda x: (x[0] is None, x[0] or 0))
    return games


# ── Phases ─────────────────────────────────────────────────────────────────────

def phase_extract(folder: Path, tool_7z: str | None, dry: bool):
    log('Phase 1 — Extract archives')
    passes = 0
    while True:
        passes += 1
        archives = [f for f in all_user_files_recursive(folder) if is_archive(f)]
        if not archives:
            log('No archives found.', 1)
            break

        log(f'Pass {passes}: {len(archives)} archive(s)', 1)
        did_work = False
        skipped = []

        for a in archives:
            log(a.name, 2)
            if dry:
                did_work = True
                continue

            tmp = Path(tempfile.mkdtemp(prefix=f'{TEMP_PREFIX}{a.stem}-', dir=folder))
            ok, err = extract_archive(a, tmp, tool_7z)
            if ok:
                flatten(tmp)
                for f in all_files(tmp):
                    safe_move(f, folder)
                shutil.rmtree(tmp, ignore_errors=True)
                a.unlink()
                did_work = True
            else:
                shutil.rmtree(tmp, ignore_errors=True)
                skipped.append(a.name)
                log(f'FAILED — {err}', 3)

        if skipped:
            log(f'Skipped (no extractor): {", ".join(skipped)}', 2)
        if dry or not did_work or passes >= 20:
            if passes >= 20:
                log('Stopped after 20 extraction passes.', 1)
            break
    print()


def phase_flatten(folder: Path, dry: bool):
    log('Phase 2 — Flatten directory structure')
    if not dry:
        flatten(folder)
    log('Done.', 1)
    print()


def phase_convert(folder: Path, chdman: str, dry: bool, keep_originals: bool):
    log('Phase 3 — Convert disc images → CHD')
    found_any = False

    for ext in DISC_META_EXTS:
        sources = sorted(f for f in all_files(folder) if f.suffix.lower() == ext)
        for src in sources:
            found_any = True
            out = folder / (src.stem + '.chd')
            existing = existing_chd_for_source(src)

            if existing:
                log(f'Skip  {src.name}  ({existing.name} already exists)', 1)
                continue

            log(f'{src.name}  →  {out.name}', 1)
            if dry:
                continue

            ok, err = convert_to_chd(src, out, chdman)
            if ok:
                if not keep_originals:
                    for sidecar in sidecar_files(src):
                        if _path_is_inside(folder, sidecar):
                            sidecar.unlink(missing_ok=True)
                        else:
                            log(f'Skip delete outside folder: {sidecar}', 2)
                    src.unlink(missing_ok=True)
            else:
                log(f'ERROR: {err}', 2)

    if not found_any:
        log('Nothing to convert.', 1)
    print()


def phase_hide(folder: Path, dry: bool) -> list[Path]:
    log('Phase 4 — Hide CHD files')

    if IS_WIN:
        visible_chds = collect_chds(folder)
    else:
        visible_chds = sorted(
            f for f in collect_chds(folder)
            if f.suffix.lower() == '.chd' and not f.name.startswith('.')
        )

    result: list[Path] = []

    for chd in visible_chds:
        if dry:
            new = chd if IS_WIN else available_hidden_chd_path(chd)
            label = chd.name if IS_WIN else f'{chd.name}  →  {new.name}'
            log(label, 1)
            result.append(new)
        else:
            new = hide(chd)
            label = f'{chd.name}  (hidden)' if IS_WIN else f'{chd.name}  →  {new.name}'
            log(label, 1)
            result.append(new)

    # Include CHDs that were already hidden from a previous run
    if not IS_WIN:
        already_hidden = sorted(
            f for f in collect_chds(folder)
            if f.name.startswith('.') and f.suffix.lower() == '.chd'
            and f not in result
        )
        result.extend(already_hidden)

    if not result:
        log('No CHD files found.', 1)
    print()
    return result


def phase_playlists(folder: Path, chd_files: list[Path], dry: bool):
    log('Phase 5 — Write M3U playlists')

    if not chd_files:
        log('No CHD files to playlist.', 1)
        print()
        return

    games = group_by_game(chd_files)

    for base, discs in sorted(games.items()):
        m3u = folder / f'{base}.m3u'
        multi = f'  ({len(discs)} discs)' if len(discs) > 1 else ''
        log(f'{m3u.name}{multi}', 1)
        if dry:
            for _, chd in discs:
                log(chd.name, 2)
            continue
        with open(m3u, 'w', encoding='utf-8', newline='\n') as f:
            for _, chd in discs:
                f.write(chd.name + '\n')   # same-directory reference
    print()


# ── Entry point ────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        prog='emuprep',
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument('folder',
                    help='ROM folder to process')
    ap.add_argument('--chdman', metavar='PATH',
                    help='Path to chdman binary (default: search PATH)')
    ap.add_argument('--7z', dest='tool_7z', metavar='PATH',
                    help='Path to 7z/7za binary (default: search PATH)')
    ap.add_argument('--no-extract', action='store_true',
                    help='Skip Phase 1+2 (archive extraction + flatten)')
    ap.add_argument('--no-convert', action='store_true',
                    help='Skip Phase 3 (BIN/CUE → CHD conversion)')
    ap.add_argument('--no-hide', action='store_true',
                    help='Skip Phase 4 (hiding CHD files)')
    ap.add_argument('--keep-originals', action='store_true',
                    help='Keep BIN/CUE/etc. after successful CHD conversion')
    ap.add_argument('-n', '--dry-run', action='store_true',
                    help='Print what would happen; make no changes')
    args = ap.parse_args()

    folder = Path(args.folder).resolve()
    if not folder.is_dir():
        sys.exit(f'Error: {folder!r} is not a directory')

    tool_7z = args.tool_7z or find_tool('7z', '7za', '7zz')
    chdman  = args.chdman  or find_tool('chdman')

    print('emuprep')
    print(f'  folder : {folder}')
    print(f'  7z     : {tool_7z or "(not found — ZIP/TAR only)"}')
    print(f'  chdman : {chdman  or "(not found — CHD conversion disabled)"}')
    print(f'  mode   : {"DRY RUN" if args.dry_run else "live"}')
    print()

    # ── Run phases ──────────────────────────────────────────────────────────────

    if not args.no_extract:
        phase_extract(folder, tool_7z, args.dry_run)
        phase_flatten(folder, args.dry_run)

    if not args.no_convert:
        if chdman:
            phase_convert(folder, chdman, args.dry_run, args.keep_originals)
        else:
            log('Phase 3 — SKIPPED (chdman not in PATH)\n')

    if not args.no_hide:
        chd_files = phase_hide(folder, args.dry_run)
    else:
        # Collect all CHDs (visible + already hidden) without touching them
        chd_files = collect_chds(folder)

    phase_playlists(folder, chd_files, args.dry_run)

    print('All done.')


if __name__ == '__main__':
    main()
