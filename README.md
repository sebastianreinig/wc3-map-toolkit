# wc3-map-toolkit

Command line tools for Warcraft III map authors who keep their map as extracted
files (scripts, SLK tables, assets) and build the `.w3x` from them:

- `slk`: read and edit SYLK object data tables (`Units\UnitData.slk`, ...) without breaking bounds or line endings
- `mpq`: audit, list, extract and delta-inject `.w3x`/`.w3m` archives through StormLib
- `replay`: decode Classic and Reforged `.w3g` replays and dump W3MMD stats messages
- `jass`: FourCC conversion and a read-only index over `war3map.j` (functions, globals, call trees, hot paths)
- `modules`: keep separate JASS module files merged into `war3map.j`
- `check`: a validator for an extracted map directory

Everything runs as `python3 -m wc3toolkit <command>`. The toolkit only uses the
Python standard library; StormLib is loaded through `ctypes`.

## Requirements

- Python 3.9 or newer
- [StormLib](https://github.com/ladislav-zezula/StormLib) as a shared library, for the `mpq` commands
  - macOS: `brew install stormlib`
  - Linux: build StormLib with `-DBUILD_SHARED_LIBS=ON` or use your distribution's package
- Optional, for the `pjass` check: git, curl, GNU make, a C compiler, flex and bison 3.x
  (macOS ships bison 2.3; `brew install bison`)

StormLib is looked up in this order: the `STORMLIB_PATH` environment variable,
`/opt/homebrew/lib`, `/usr/local/lib`, `/usr/lib`, then `ctypes.util.find_library("storm")`.

Tested on macOS with StormLib 9.x. Linux should work. Windows is untested.

## Install

```sh
git clone <this repository> wc3-map-toolkit
cd wc3-map-toolkit
python3 -m wc3toolkit --help

# optional: install the `wc3toolkit` command
python3 -m pip install .

# optional: build pjass and fetch common.j / Blizzard.j into tools/jass/
bash scripts/setup_pjass.sh
```

`setup_pjass.sh` downloads the current-patch headers from the public
[lep/jassdoc](https://github.com/lep/jassdoc) repository and removes its `/** */`
doc blocks, which pjass cannot parse. It does not download patch 1.26 headers.
To check scripts for 1.26, copy `common.j` and `Blizzard.j` from your own
installation into a folder and run `bash scripts/setup_pjass.sh --legacy-headers <folder>`;
they end up in `tools/jass/1.26/`. Nothing in `tools/` is committed.

## Usage

The examples use a map extracted to `MyMap/` (with `MyMap/war3map.j`,
`MyMap/war3map.wts`, `MyMap/Units/*.slk`, ...).

### slk

```sh
# one row by ID in every .slk table and .txt section of a directory
python3 -m wc3toolkit slk inspect MyMap/Units hfoo --columns HP,goldcost,abilList

# change cells by column name (prints a diff with --dry-run)
python3 -m wc3toolkit slk set MyMap/Units/UnitBalance.slk hfoo HP=450 goldcost=140

# copy a row under a new ID in every table that has it, growing B;Y
python3 -m wc3toolkit slk clone MyMap/Units hfoo h000 --replace-in name
```

Edits only touch the lines of the edited row and the `B;` bounds record. Values
are written as numbers when they look like numbers, otherwise as quoted strings.
Tables keep CRLF line endings; bytes are preserved as read (latin-1 round trip,
so UTF-8 text survives).

Some tables saved by spreadsheet tools position cells with `F;` records and
`C;` records that have no `;X` (SYLK cursor). The parser follows the cursor.
For such rows `slk set` only changes existing cells in place.

### mpq

```sh
python3 -m wc3toolkit mpq audit build/MyMap.w3x                # read-only, prints CRC32 + SHA-1
python3 -m wc3toolkit mpq list build/MyMap.w3x --pattern 'units\*.slk'
python3 -m wc3toolkit mpq extract build/MyMap.w3x war3map.j 'Units\UnitUI.slk' --out extracted

# copy the editor-saved map and replace only files that changed
python3 -m wc3toolkit mpq inject build/MyMap.w3x --base pristine/MyMap.w3x \
    --dir MyMap --audit
python3 -m wc3toolkit mpq inject build/MyMap.w3x --base pristine/MyMap.w3x \
    --add MyMap/war3map.j war3map.j --add MyMap/war3map.j 'Scripts\war3map.j'
```

`audit` checks the HM3W header and MPQ offset, that `war3map.j` and
`Scripts\war3map.j` match when both exist, CRLF line endings and SLK bounds of
every table in the archive, and the UnitUI `file` column (`--target legacy`
requires it instead). It exits 1 on any failure.

`inject` never rebuilds an archive. With `--base` it copies the pristine map to
the output and adds files in one pass with `SFileAddFileEx(..., MPQ_FILE_REPLACEEXISTING)`.
Files whose bytes already match the archive copy are skipped (`--force` injects
anyway). Afterwards every injected file is read back and compared, and the
CRC32 and SHA-1 of the result are printed. Injected files are stored
uncompressed unless you pass `--compress` (zlib). `--in-place` modifies an
archive directly; `--dry-run` only shows the plan. A manifest file
(`--manifest`) holds `disk/path => Archive\Name` lines.

### replay

```sh
python3 -m wc3toolkit replay dump games/LastReplay.w3g        # header, block recovery, map path, players
python3 -m wc3toolkit replay w3mmd games/LastReplay.w3g       # players, flags, final variables, event tables
python3 -m wc3toolkit replay w3mmd games/LastReplay.w3g --event wave_end --json
```

Event tables use the argument names from the map's `DefEvent` messages.
`replay dump --out stream.bin` writes the decompressed replay data.

### jass

```sh
python3 -m wc3toolkit jass lookup hfoo 1095262842 --script MyMap/war3map.j --units-dir MyMap/Units
python3 -m wc3toolkit jass func InitCustomTriggers --script MyMap/war3map.j
python3 -m wc3toolkit jass calls main --depth 2 --script MyMap/war3map.j
python3 -m wc3toolkit jass global udg_Hashtable --script MyMap/war3map.j
python3 -m wc3toolkit jass hotpaths --script MyMap/war3map.j
```

`lookup` converts FourCC <-> integer, names the object from the SLK/TXT data
(with `--units-dir`) and lists every script line that uses it. `func` and
`calls` show callers and callees, including code pointers (`function X`) and
`ExecuteFunc("X")`. `hotpaths` lists attack/damage event registrations,
periodic timers sorted by period, group/location/effect allocations and the
functions issuing the most orders.

### modules

Module files are `*.j` files with these sections:

```jass
// === MODULE GLOBALS ===
    integer MyFeature_Count = 0
// === END MODULE GLOBALS ===

// === MODULE FUNCTIONS ===
function MyFeature_Init takes nothing returns nothing
endfunction
// === END MODULE FUNCTIONS ===
```

`war3map.j` needs two marker pairs, one inside `globals` and one before the
first function that calls module code:

```jass
    // >>> JASS_MODULES_GLOBALS_START >>>
    // <<< JASS_MODULES_GLOBALS_END <<<
    // >>> JASS_MODULES_FUNCTIONS_START >>>
    // <<< JASS_MODULES_FUNCTIONS_END <<<
```

```sh
python3 -m wc3toolkit modules check --modules-dir MyMap/jass_modules --script MyMap/war3map.j   # read-only
python3 -m wc3toolkit modules merge --modules-dir MyMap/jass_modules --script MyMap/war3map.j
```

Modules are merged in file-name order. The script's line endings (LF or CRLF)
are kept.

### check

```sh
python3 -m wc3toolkit check MyMap
python3 -m wc3toolkit check MyMap --common-j path/common.j --blizzard-j path/Blizzard.j --pjass path/pjass
python3 -m wc3toolkit check MyMap --target legacy --skip pjass --allow-ability Aatk
python3 -m wc3toolkit check --list
```

| Check | What it looks for |
| --- | --- |
| `slk-bounds` | `B;Y/X` bounds smaller than the largest cell, or a wrong `D` record |
| `crlf` | LF or mixed line endings in `.slk`, `.wts`, `war3map*.txt`, `Units/*.txt` |
| `unitui-file-column` | a `file` column in `UnitUI.slk` (or a missing one with `--target legacy`) |
| `script-copies` | `war3map.j` and `Scripts/war3map.j` differ |
| `jass-string-escapes` | escapes other than `\b \t \r \n \f \" \\` in string literals |
| `jass-duplicates` | duplicate function, native or global names |
| `jass-local-order` | `local` declarations after the first statement |
| `jass-filter-sleep` | `Filter`/`Condition` callbacks that call `TriggerSleepAction`, `PolledWait`, `TriggerSyncReady`, ... directly (error) or through helper functions (warning) |
| `jass-native-arity` | `Blz*` native calls with a different argument count than `common.j` declares (`--native-prefix ''` checks all natives) |
| `ability-refs` | ability IDs in `UnitAbilities.slk` that are not in `AbilityData.slk` or `war3map.w3a` (warning; whitelist with `--allow-ability` or `--ability-whitelist`) |
| `pjass` | pjass syntax and type errors |

Without `--common-j`, `--blizzard-j` and `--pjass` the files from the
checkout's `tools/jass/` (or `$WC3TOOLKIT_JASS_DIR`, useful after `pip install`)
are used when present; otherwise those checks are skipped. The exit code is 1
when a check fails (`--strict` also fails on warnings).

## Warcraft III pitfalls this guards against

- **Stale SYLK bounds hang the loader.** The game pre-allocates rows from the
  `B;Y<rows>;X<cols>` record. Appending a row without growing it can make the
  map hang silently while loading. `slk set`/`clone` grow the record; `check`
  and `mpq audit` verify it.
- **The UnitUI `file` column crashes Reforged.** Since patch 3.0, a `file`
  column in `Units\UnitUI.slk` crashes the game on match start without an
  error message. Patch 1.26 to 1.28 maps need that column for unit models.
- **LF line endings empty the string table.** A `war3map.wts` saved with Unix
  LF makes every `TRIGSTR_*` lookup return an empty string (no map name,
  description or tooltips). SLK and TXT tables are expected in CRLF as well.
- **A single backslash in a JASS string breaks compilation.** `"war3mapImported\Model.mdx"`
  contains the invalid escape `\M`; the map fails to load with an unknown
  compile error. Write `"war3mapImported\\Model.mdx"`.
- **Rebuilding the MPQ costs performance.** Creating a new archive from
  extracted files drops the 512-byte HM3W header and the editor's table and
  sector layout. Maps rebuilt this way were observed to run with heavy FPS drops
  in Reforged. `mpq inject` copies an editor-saved map and replaces only the
  changed files in one pass.
- **Sleeping inside a trigger condition aborts the thread.** `TriggerSleepAction`,
  `PolledWait` or `TriggerSyncReady` inside a `Filter`/`Condition` callback ends
  the thread at that point; the rest of the function never runs. Start a
  0-second timer from the condition and do the waiting work there.

## Limitations

- `mpq list`, `audit` and `extract --all` need the archive's `(listfile)`.
  Without it, `audit` falls back to a list of well-known file names.
- `mpq inject` cannot add new names to an archive whose hash table is full
  (StormLib error 28). Replacing existing files still works.
- MPQ names are case-insensitive: `Units\X.slk` and `units\X.slk` are the same
  archive entry.
- `replay dump` decodes host, game name, map path and player names on a
  best-effort basis; the block decoder itself handles Classic (8-byte block
  headers) and Reforged (12-byte block headers, non-finalized zlib streams).
- The JASS index is regex based and assumes one statement per line, as in
  World Editor and JassHelper output.

## Origin

The toolkit started as the build and validation scripts of the HELLHALT TD map
project and was generalized for any map.

## License

MIT, see [LICENSE](LICENSE).
