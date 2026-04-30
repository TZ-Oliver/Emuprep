# emuprep

A single-file Python tool that takes a messy folder of PS1, Saturn, or other disc-based console ROMs and turns it into a clean, emulator-ready library in one shot.

```
python3 emuprep.py /path/to/roms
```

---

## What it does

Runs five phases in order:

**1. Extract archives**
Extracts every ZIP, RAR, 7z, TAR, GZ, BZ2, XZ, CBZ, CBR, CB7, and compound `.tar.gz`/`.tar.bz2`/`.tar.xz` file it finds. Runs in repeated passes until no archives remain, so archives nested inside archives are handled automatically. Extracted archives are deleted on success.

**2. Flatten**
Moves every file from every subdirectory up to the root folder, then removes the now-empty subdirectories. Filename conflicts are resolved by appending `_1`, `_2`, etc.

**3. Convert to CHD**
Converts all disc images to the CHD format using `chdman`. Supported source formats:

| Files | Format |
|---|---|
| `.cue` + `.bin` / `.img` | CUE sheet + raw binary (most PS1/Saturn ROMs) |
| `.mds` + `.mdf` | Alcohol 120% |
| `.ccd` + `.img` / `.sub` | CloneCD |
| `.gdi` + track files | Dreamcast GDI |
| `.iso` | Raw ISO |

After a successful conversion the source files (`.cue`, `.bin`, `.mds`, `.mdf`, etc.) are deleted. Use `--keep-originals` to skip this. Originals are only deleted after `chdman` creates a verified non-empty CHD.

If a visible or hidden `.chd` with the same stem already exists, conversion is skipped — so re-running the tool is safe.

**4. Hide CHD files**
Keeps the folder tidy so your emulator's game browser shows only playlists:

- **Linux / macOS** — renames `Game Name.chd` → `.Game Name.chd` (dot-prefix)
- **Windows** — applies the hidden file attribute (`attrib +H`) without renaming

**5. Write M3U playlists**
Creates one `.m3u` playlist per game. Multi-disc titles are grouped automatically by detecting disc-number patterns in the filename (`(Disc 1)`, `(Disc 2)`, `(CD1)`, `(Disk 2)`, etc.) and sorted into the correct order. The playlist strips the disc number from its own filename:

```
Epic RPG (Disc 1).chd  ┐
Epic RPG (Disc 2).chd  ├─→  Epic RPG.m3u
Epic RPG (Disc 3).chd  ┘

Solo Game (USA).chd  ──────→  Solo Game (USA).m3u
```

M3U files reference CHDs by filename only (no path prefix), so they work regardless of where the folder lives.

---

## Requirements

**Python 3.8+** — no third-party packages needed.

**chdman** (required for Phase 3)
Part of the MAME tools package. Download from [mamedev.org](https://www.mamedev.org/) or install via your package manager:

```bash
# Debian / Ubuntu
sudo apt install mame-tools

# Arch
sudo pacman -S mame-tools

# macOS
brew install mame
```

On Windows, download the MAME binary package and put `chdman.exe` somewhere on your PATH, or pass `--chdman C:\path\to\chdman.exe`.

**7z / 7za** (required for RAR, 7z, CBR, CB7)
Without this, ZIP/TAR variants and bare GZ/BZ2/XZ streams are handled natively. RAR archives — the most common format for ROM distribution — will fail to extract.

```bash
# Debian / Ubuntu
sudo apt install 7zip        # or p7zip-full on older distros

# Arch
sudo pacman -S 7zip

# macOS
brew install sevenzip

# Windows
# Install 7-Zip from https://www.7-zip.org/ and add to PATH
```

---

## Usage

```
python3 emuprep.py <folder> [options]
```

### Options

| Flag | Effect |
|---|---|
| `--chdman PATH` | Path to `chdman` if it isn't on your PATH |
| `--7z PATH` | Path to `7z`/`7za` if it isn't on your PATH |
| `--no-extract` | Skip Phases 1 and 2 (extraction and flatten) |
| `--no-convert` | Skip Phase 3 (CHD conversion) |
| `--no-hide` | Skip Phase 4 (leave CHD files visible) |
| `--keep-originals` | Don't delete BIN/CUE/etc. after conversion |
| `-n` / `--dry-run` | Print what would happen; make no changes |

### Examples

Preview everything without touching any files:
```bash
python3 emuprep.py /mnt/roms/psx --dry-run
```

Run with explicit tool paths (useful when tools aren't on PATH):
```bash
python3 emuprep.py /mnt/roms/saturn \
  --chdman /opt/mame/chdman \
  --7z /usr/bin/7za
```

Only rebuild playlists (CHDs already exist and are hidden):
```bash
python3 emuprep.py /mnt/roms/psx --no-extract --no-convert --no-hide
```

Convert and keep the originals as a backup:
```bash
python3 emuprep.py /mnt/roms/psx --keep-originals
```

---

## Recommended first run

Always do a dry run first to check what will happen:

```bash
python3 emuprep.py /your/rom/folder --dry-run
```

Then run live with `--keep-originals` until you've confirmed the CHDs are good:

```bash
python3 emuprep.py /your/rom/folder --keep-originals
```

Once you're happy, run again without `--keep-originals` to clean up the source files, or delete them manually.

---

## Result

After a full run your folder will contain:

```
/roms/
  Game Name.m3u                    ← load this in your emulator
  Multi Disc Game.m3u              ← points to all discs
  .Game Name.chd                   ← hidden (Linux/macOS)
  .Multi Disc Game (Disc 1).chd    ← hidden
  .Multi Disc Game (Disc 2).chd    ← hidden
```

On Windows the CHD files have the same names but carry the hidden file attribute.

---

## Notes

- The tool is idempotent — re-running it on an already-processed folder is safe. Archives that are gone won't be re-extracted, CHDs that exist won't be re-converted, and playlists will be rewritten to reflect current state.
- If a conversion fails, the original source files are left in place so nothing is lost.
- Naming conflicts during extraction are resolved automatically with a numeric suffix.
- Archive extraction rejects unsafe member paths, symlinks, hardlinks, and device files before unpacking ZIP/TAR archives.
- If flattening has to rename a CUE or GDI sidecar file because of a filename conflict, the matching CUE/GDI metadata is rewritten to point at the new filename.
- Cleanup never deletes files outside the target ROM folder, even if a metadata file references an external sidecar path.
- The Windows `attrib +H` path has not been tested directly (development is on Linux). Run with `--dry-run` first on Windows.

## Development

Run the built-in test suite with:

```bash
python3 -m unittest discover -s tests
```
