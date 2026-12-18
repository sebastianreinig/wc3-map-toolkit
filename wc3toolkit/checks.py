"""Generic pre-publish checks for an extracted Warcraft III map directory.

Each check guards against a problem that the game reports badly or not at all
(silent load hangs, crashes on game start, empty strings, aborted threads).
Run ``python3 -m wc3toolkit check --list`` for the list of checks.
"""

import os
import re
import struct
import subprocess
from collections import Counter

from . import slk as slkmod
from .jass_index import JassIndex, param_count
from .mpq import unitui_has_file_column
from .textfiles import crlf_problem, unique_files

TOOLKIT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Where scripts/setup_pjass.sh installs pjass and the headers; override with $WC3TOOLKIT_JASS_DIR.
DEFAULT_JASS_DIR = os.environ.get("WC3TOOLKIT_JASS_DIR") or os.path.join(TOOLKIT_ROOT, "tools", "jass")

CHECKS = (
    ("slk-bounds", "SYLK B;Y/X bounds cover every cell (stale bounds can hang map loading)"),
    ("crlf", "CRLF line endings on .slk, .wts, war3map*.txt and Units/*.txt"),
    ("unitui-file-column", "UnitUI.slk has no legacy 'file' column (crashes patch 3.0+ on game start)"),
    ("script-copies", "war3map.j and Scripts/war3map.j are identical when both exist"),
    ("jass-string-escapes", "only \\b \\t \\r \\n \\f \\\" \\\\ escapes in JASS strings (others fail to compile)"),
    ("jass-duplicates", "no duplicate function, native or global names"),
    ("jass-local-order", "every 'local' precedes the first statement of its function"),
    ("jass-filter-sleep", "no TriggerSleepAction/PolledWait in Filter/Condition callbacks (thread aborts)"),
    ("jass-native-arity", "Blz* native calls pass the argument count declared in common.j"),
    ("ability-refs", "UnitAbilities.slk only references abilities defined in AbilityData.slk / war3map.w3a"),
    ("pjass", "pjass static syntax and type check against common.j + Blizzard.j"),
)

SLEEP_NATIVES = {"TriggerSleepAction", "TriggerSyncReady", "TriggerWaitForSound", "SyncSelections"}
# Used when no Blizzard.j is given; with Blizzard.j the sleeping BJ functions are derived from it.
SLEEP_BJ_FALLBACK = {"PolledWait", "WaitForSoundBJ", "SyncSelectionsBJ", "WaitTransmissionDuration"}
VALID_ESCAPES = set('btrnf"\\')  # same set as the pjass lexer


class Report(object):
    def __init__(self, max_findings):
        self.max_findings = max_findings
        self.items = []

    def add(self, status, check, message, details=()):
        self.items.append((status, check, message, list(details)))

    def counts(self):
        c = Counter(item[0] for item in self.items)
        return c["FAIL"], c["WARN"]

    def render(self):
        for status, check, message, details in self.items:
            print("[%-4s] %s: %s" % (status, check, message))
            for line in details[:self.max_findings]:
                print("         %s" % line)
            if len(details) > self.max_findings:
                print("         ... %d more" % (len(details) - self.max_findings))


# --- file discovery -----------------------------------------------------------


def walk_files(map_dir):
    out = []
    for root, dirs, files in os.walk(map_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for fn in sorted(files):
            if not fn.startswith("."):
                out.append(os.path.join(root, fn))
    return unique_files(out)


def is_text_table(map_dir, path):
    rel = os.path.relpath(path, map_dir)
    parts = rel.replace("\\", "/").split("/")
    low = parts[-1].lower()
    if low.endswith((".slk", ".wts")):
        return True
    if low.endswith(".txt"):
        if len(parts) == 1 and low.startswith("war3map"):
            return True
        return len(parts) == 2 and parts[0].lower() == "units"
    return False


def rel(map_dir, path):
    return os.path.relpath(path, map_dir)


# --- SLK checks ---------------------------------------------------------------


def check_slk_bounds(report, map_dir, files):
    slks = [p for p in files if p.lower().endswith(".slk")]
    problems = []
    for path in slks:
        bad = slkmod.bounds_problem(slkmod.parse_slk(path))
        if bad:
            problems.append(bad.replace(os.path.basename(path), rel(map_dir, path), 1))
    if not slks:
        report.add("SKIP", "slk-bounds", "no .slk files found")
    elif problems:
        report.add("FAIL", "slk-bounds", "%d of %d tables have stale bounds" % (len(problems), len(slks)), problems)
    else:
        report.add("OK", "slk-bounds", "%d tables, every B;Y/X record covers all cells" % len(slks))


def check_crlf(report, map_dir, files):
    targets = [p for p in files if is_text_table(map_dir, p)]
    problems = []
    for path in targets:
        with open(path, "rb") as f:
            msg = crlf_problem(f.read())
        if msg:
            problems.append("%s %s" % (rel(map_dir, path), msg))
    if problems:
        report.add("FAIL", "crlf", "%d of %d text tables are not CRLF" % (len(problems), len(targets)), problems)
    else:
        report.add("OK", "crlf", "%d text tables use CRLF" % len(targets))


def check_unitui(report, map_dir, files, target):
    uis = [p for p in files if os.path.basename(p).lower() == "unitui.slk"]
    if not uis:
        report.add("SKIP", "unitui-file-column", "no UnitUI.slk found")
        return
    problems = []
    for path in uis:
        with open(path, "rb") as f:
            has_file = unitui_has_file_column(f.read())
        if target == "reforged" and has_file:
            problems.append("%s has a 'file' column" % rel(map_dir, path))
        if target == "legacy" and not has_file:
            problems.append("%s lacks the 'file' column patch 1.26-1.28 needs" % rel(map_dir, path))
    if problems:
        report.add("FAIL", "unitui-file-column", "UnitUI.slk does not match the %s target" % target, problems)
    else:
        report.add("OK", "unitui-file-column", "%d UnitUI.slk file(s) match the %s target" % (len(uis), target))


def _object_ids_w3o(data, optional_ints=True):
    """Parse a war3map.w3a-style object file (versions 1-3) and return all object ids."""
    pos = 0
    version = struct.unpack_from("<i", data, pos)[0]
    pos += 4
    if version not in (1, 2, 3):
        raise ValueError("unsupported object file version %d" % version)
    ids = set()
    for _table in range(2):
        count = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if count > 200000:
            raise ValueError("implausible object count")
        for _ in range(count):
            orig, new = data[pos:pos + 4], data[pos + 4:pos + 8]
            pos += 8
            ids.add(orig.decode("latin-1"))
            if new.strip(b"\x00"):
                ids.add(new.decode("latin-1"))
            sets = 1
            if version >= 3:
                sets = struct.unpack_from("<I", data, pos)[0]
                pos += 4
            for _s in range(sets):
                if version >= 3:
                    pos += 4  # set flag
                mods = struct.unpack_from("<I", data, pos)[0]
                pos += 4
                for _m in range(mods):
                    pos += 4  # modification id
                    vtype = struct.unpack_from("<i", data, pos)[0]
                    pos += 4
                    if optional_ints:
                        pos += 8  # level, data pointer
                    if vtype in (0, 1, 2):
                        pos += 4
                    elif vtype == 3:
                        pos = data.index(b"\x00", pos) + 1
                    else:
                        raise ValueError("unknown value type %d" % vtype)
                    pos += 4  # end token
    if pos > len(data):
        raise ValueError("truncated object file")
    return ids


def object_ids_from_w3a(path):
    """Return (ids, method). Falls back to a heuristic scan if the file cannot be parsed."""
    with open(path, "rb") as f:
        data = f.read()
    try:
        return _object_ids_w3o(data), "parsed"
    except (struct.error, ValueError, IndexError):
        return set(m.group(0).decode("ascii") for m in re.finditer(rb"[A-Za-z0-9]{4}", data)), "heuristic"


def load_whitelist(path):
    ids = set()
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0]
            ids.update(tok.strip().strip("'\"") for tok in re.split(r"[\s,]+", line) if tok.strip())
    return ids


def check_ability_refs(report, map_dir, files, allowed):
    ua_files = [p for p in files if os.path.basename(p).lower() == "unitabilities.slk"]
    if not ua_files:
        report.add("SKIP", "ability-refs", "no UnitAbilities.slk found")
        return
    ad_files = [p for p in files if os.path.basename(p).lower() == "abilitydata.slk"]
    known = set(allowed)
    notes = []
    for path in ad_files:
        known.update(i for i in slkmod.row_ids(slkmod.parse_slk(path)) if i)
    w3a = [p for p in files if os.path.basename(p).lower() == "war3map.w3a"]
    for path in w3a:
        ids, method = object_ids_from_w3a(path)
        known.update(ids)
        if method != "parsed":
            notes.append("%s could not be parsed; used a heuristic id scan" % rel(map_dir, path))
    if not ad_files and not w3a:
        report.add("SKIP", "ability-refs", "no AbilityData.slk or war3map.w3a to compare against")
        return

    unknown = []
    checked = 0
    for path in ua_files:
        parsed = slkmod.parse_slk(path)
        cols = [parsed["col_to_x"][c] for c in ("abilList", "heroAbilList", "auto") if c in parsed["col_to_x"]]
        for y, row in sorted(parsed["rows"].items()):
            if y == 1:
                continue
            uid = row.get(1, "").strip('"')
            for x in cols:
                for tok in row.get(x, "").strip('"').split(","):
                    tok = tok.strip()
                    if not tok or tok == "_":
                        continue
                    checked += 1
                    if len(tok) != 4:
                        unknown.append("%s: malformed ability token %r (%s)" % (uid, tok, parsed["headers"][x]))
                    elif tok not in known:
                        unknown.append("%s: %s (%s)" % (uid, tok, parsed["headers"][x]))
    if unknown:
        report.add("WARN", "ability-refs", "%d of %d ability references are not defined "
                   "(whitelist engine/built-in ids with --allow-ability)" % (len(unknown), checked), notes + unknown)
    else:
        report.add("OK", "ability-refs", "%d ability references resolve (%d known ids)" % (checked, len(known)), notes)


# --- JASS checks --------------------------------------------------------------


def check_script_copies(report, map_dir):
    a = os.path.join(map_dir, "war3map.j")
    b = os.path.join(map_dir, "Scripts", "war3map.j")
    if not (os.path.isfile(a) and os.path.isfile(b)):
        report.add("SKIP", "script-copies", "only one map script copy present")
        return
    with open(a, "rb") as fa, open(b, "rb") as fb:
        same = fa.read() == fb.read()
    if same:
        report.add("OK", "script-copies", "war3map.j and Scripts/war3map.j are identical")
    else:
        report.add("WARN", "script-copies", "war3map.j and Scripts/war3map.j differ; the game loads only one")


def check_string_escapes(report, jass):
    problems = []
    in_str = False
    for lineno, line in enumerate(jass.lines, 1):
        if not in_str and '"' not in line:
            continue
        if in_str and '"' not in line and "\\" not in line:
            continue
        in_raw = False
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_str:
                if ch == "\\":
                    nxt = line[i + 1] if i + 1 < n else ""
                    if not nxt or nxt not in VALID_ESCAPES:
                        problems.append("L%d: invalid escape '\\%s' in string: %s" % (lineno, nxt, line.strip()[:120]))
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
            elif in_raw:
                if ch == "'":
                    in_raw = False
            elif ch == '"':
                in_str = True
            elif ch == "'":
                in_raw = True
            elif ch == "/" and line.startswith("//", i):
                break
            i += 1
    if problems:
        report.add("FAIL", "jass-string-escapes", "%d invalid escape sequence(s); write paths as "
                   "\"war3mapImported\\\\File.mdx\"" % len(problems), problems)
    else:
        report.add("OK", "jass-string-escapes", "no invalid escape sequences in string literals")


def check_duplicates(report, jass):
    defs = {}
    for lineno, clean in enumerate(jass.clean, 1):
        m = re.match(r"^\s*(?:constant\s+)?(?:function|native)\s+(\w+)\s+takes\b", clean)
        if m:
            defs.setdefault(m.group(1), []).append(lineno)
    problems = ["function/native %s defined at %s" % (name, ", ".join("L%d" % l for l in lines))
                for name, lines in sorted(defs.items()) if len(lines) > 1]
    gdefs = {}
    for g in jass.global_decls:
        gdefs.setdefault(g["name"], []).append(g["line"])
    problems += ["global %s declared at %s" % (name, ", ".join("L%d" % l for l in lines))
                 for name, lines in sorted(gdefs.items()) if len(lines) > 1]
    if problems:
        report.add("FAIL", "jass-duplicates", "%d duplicate name(s)" % len(problems), problems)
    else:
        report.add("OK", "jass-duplicates", "%d functions/natives and %d globals, no duplicates" % (
            len(defs), len(gdefs)))


def check_local_order(report, jass):
    problems = []
    for fn in jass.functions:
        seen_statement = False
        for lineno in range(fn["start"] + 1, fn["end"]):
            s = jass.clean[lineno - 1].strip()
            if not s:
                continue
            if re.match(r"^local\s", s):
                if seen_statement:
                    problems.append("L%d in %s: %s" % (lineno, fn["name"], s[:120]))
            else:
                seen_statement = True
    if problems:
        report.add("FAIL", "jass-local-order", "%d local declaration(s) after a statement" % len(problems), problems)
    else:
        report.add("OK", "jass-local-order", "locals precede statements in all %d functions" % len(jass.functions))


def _sleeping_functions(indexes, base):
    """Fixpoint over call graphs: {function: callee that makes it sleep}."""
    via = {}
    changed = True
    while changed:
        changed = False
        for index in indexes:
            for name, edges in index.graph().items():
                if name in via or name in base:
                    continue
                for callee, kind, _ in edges:
                    if kind == "call" and (callee in base or callee in via):
                        via[name] = callee
                        changed = True
                        break
    return via


def check_filter_sleep(report, jass, blizzard_j, extra_sleepers):
    filters = {}
    for lineno, clean in enumerate(jass.clean, 1):
        for m in re.finditer(r"\b(?:Filter|Condition)\s*\(\s*function\s+(\w+)\s*\)", clean):
            filters.setdefault(m.group(1), lineno)
    base = set(SLEEP_NATIVES) | set(extra_sleepers)
    if blizzard_j and os.path.isfile(blizzard_j):
        bj_via = _sleeping_functions([JassIndex(blizzard_j)], base)
        base |= set(bj_via)
    else:
        base |= SLEEP_BJ_FALLBACK
    via = _sleeping_functions([jass], base)

    errors, warnings = [], []
    for name, lineno in sorted(filters.items()):
        fn = jass.funcs_by_name.get(name)
        if not fn:
            continue
        direct = [c for c, kind, _ in jass.graph()[name] if kind == "call" and c in base]
        if direct:
            errors.append("%s (used at L%d) calls %s" % (name, lineno, direct[0]))
        elif name in via:
            chain = [name]
            while chain[-1] in via and len(chain) < 12:
                chain.append(via[chain[-1]])
            warnings.append("%s (used at L%d) may sleep via %s" % (name, lineno, " -> ".join(chain)))
    if errors:
        report.add("FAIL", "jass-filter-sleep", "%d Filter/Condition callback(s) sleep; the thread aborts there "
                   "(start a 0-second timer instead)" % len(errors), errors + warnings)
    elif warnings:
        report.add("WARN", "jass-filter-sleep", "%d callback(s) reach a sleeping function through helper "
                   "calls" % len(warnings), warnings)
    else:
        report.add("OK", "jass-filter-sleep", "%d Filter/Condition callbacks never sleep" % len(filters))


def parse_natives(path):
    natives = {}
    with open(path, "rb") as f:
        for raw in f.read().decode("latin-1").splitlines():
            m = re.match(r"^\s*(?:constant\s+)?native\s+(\w+)\s+takes\s+(.+?)\s+returns\s+\w+", raw.split("//")[0])
            if m:
                natives[m.group(1)] = param_count(m.group(2))
    return natives


def count_call_args(after_paren):
    """Count top-level arguments in the text following an opening parenthesis."""
    depth, commas, has_token, in_str, in_raw, esc = 1, 0, False, False, False, False
    for ch in after_paren:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if in_raw:
            if ch == "'":
                in_raw = False
            continue
        if ch == '"':
            in_str = has_token = True
        elif ch == "'":
            in_raw = has_token = True
        elif ch == "(":
            depth += 1
            has_token = True
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return commas + 1 if has_token else 0
        elif ch == "," and depth == 1:
            commas += 1
        elif not ch.isspace() and depth == 1:
            has_token = True
    return -1


def check_native_arity(report, jass, common_j, prefix):
    if not common_j or not os.path.isfile(common_j):
        report.add("SKIP", "jass-native-arity", "no common.j (pass --common-j or run scripts/setup_pjass.sh)")
        return
    natives = parse_natives(common_j)
    natives.update({name: info["argc"] for name, info in jass.natives.items()})
    pat = re.compile(r"\b(%s\w*)\s*\(" % re.escape(prefix)) if prefix else re.compile(r"\b(\w+)\s*\(")
    checked = 0
    problems, unknown = [], []
    for lineno, clean in enumerate(jass.clean, 1):
        s = clean.strip()
        if not s or re.match(r"^(?:constant\s+)?(?:native|function)\s", s):
            continue
        for m in pat.finditer(clean):
            name = m.group(1)
            if name in jass.funcs_by_name:
                continue
            if name not in natives:
                if prefix and name.startswith(prefix):
                    unknown.append("L%d: %s is not declared in common.j" % (lineno, name))
                continue
            checked += 1
            got = count_call_args(clean[m.end():])
            if got != natives[name]:
                problems.append("L%d: %s takes %d argument(s), got %d: %s" % (
                    lineno, name, natives[name], got, jass.lines[lineno - 1].strip()[:120]))
    label = "%s* native" % prefix if prefix else "native"
    if problems:
        report.add("FAIL", "jass-native-arity", "%d %s call(s) with a wrong argument count" % (len(problems), label),
                   problems + unknown)
    elif unknown:
        report.add("WARN", "jass-native-arity", "%d call(s) to %ss missing from common.j (newer patch?)" % (
            len(unknown), label), unknown)
    else:
        report.add("OK", "jass-native-arity", "%d %s calls match common.j (%d natives known)" % (
            checked, label, len(natives)))


def run_pjass(report, pjass, common_j, blizzard_j, script, extra_args):
    missing = [label for label, path in (("pjass binary", pjass), ("common.j", common_j), ("Blizzard.j", blizzard_j))
               if not path or not os.path.isfile(path)]
    if missing:
        report.add("SKIP", "pjass", "missing %s (run scripts/setup_pjass.sh or pass the paths)" % ", ".join(missing))
        return
    cmd = [pjass] + list(extra_args) + [common_j, blizzard_j, script]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.add("FAIL", "pjass", "could not run pjass: %s" % exc)
        return
    out = [l.strip() for l in res.stdout.decode("utf-8", errors="replace").splitlines() if l.strip()]
    if res.returncode != 0:
        report.add("FAIL", "pjass", "pjass reported errors (exit code %d)" % res.returncode, out)
    else:
        report.add("OK", "pjass", out[-1] if out else "passed")


# --- runner -------------------------------------------------------------------


def _default(path, *names):
    if path:
        return path
    for name in names:
        candidate = os.path.join(DEFAULT_JASS_DIR, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def run_checks(args):
    map_dir = args.map_dir
    if not os.path.isdir(map_dir):
        raise SystemExit("error: map directory not found: %s" % map_dir)
    names = [c[0] for c in CHECKS]
    selected = set(args.only or names) - set(args.skip or [])
    for name in (args.only or []) + (args.skip or []):
        if name not in names:
            raise SystemExit("error: unknown check %r (see --list)" % name)

    report = Report(args.max_findings)
    files = walk_files(map_dir)

    if "slk-bounds" in selected:
        check_slk_bounds(report, map_dir, files)
    if "crlf" in selected:
        check_crlf(report, map_dir, files)
    if "unitui-file-column" in selected:
        check_unitui(report, map_dir, files, args.target)
    if "ability-refs" in selected:
        allowed = set(args.allow_ability or [])
        if args.ability_whitelist:
            allowed |= load_whitelist(args.ability_whitelist)
        check_ability_refs(report, map_dir, files, allowed)
    if "script-copies" in selected:
        check_script_copies(report, map_dir)

    script = args.script
    if not script:
        for candidate in (os.path.join(map_dir, "war3map.j"), os.path.join(map_dir, "Scripts", "war3map.j")):
            if os.path.isfile(candidate):
                script = candidate
                break
    jass_checks = [n for n in names if n.startswith("jass-") or n == "pjass"]
    if not script:
        for name in jass_checks:
            if name in selected:
                report.add("SKIP", name, "no war3map.j found (pass --script)")
    else:
        jass = JassIndex(script)
        common_j = _default(args.common_j, "common.j")
        blizzard_j = _default(args.blizzard_j, "Blizzard.j", "blizzard.j")
        if "jass-string-escapes" in selected:
            check_string_escapes(report, jass)
        if "jass-duplicates" in selected:
            check_duplicates(report, jass)
        if "jass-local-order" in selected:
            check_local_order(report, jass)
        if "jass-filter-sleep" in selected:
            check_filter_sleep(report, jass, blizzard_j, args.sleep_func or [])
        if "jass-native-arity" in selected:
            check_native_arity(report, jass, common_j, args.native_prefix)
        if "pjass" in selected:
            run_pjass(report, _default(args.pjass, "pjass"), common_j, blizzard_j, script, args.pjass_arg or [])

    print("CHECK: %s%s" % (map_dir, " (script: %s)" % script if script else ""))
    report.render()
    failed, warned = report.counts()
    bad = failed or (args.strict and warned)
    print("RESULT: %s (%d failed, %d warning(s))" % ("FAIL" if bad else "PASS", failed, warned))
    return 1 if bad else 0


def cmd_check(args):
    if args.list:
        for name, text in CHECKS:
            print("%-20s %s" % (name, text))
        return 0
    if not args.map_dir:
        raise SystemExit("error: pass the extracted map directory (or --list)")
    return run_checks(args)


def register(subparsers):
    p = subparsers.add_parser("check", help="generic validator for an extracted map directory")
    p.add_argument("map_dir", nargs="?", help="directory with war3map.j, war3map.wts, Units/*.slk, ...")
    p.add_argument("--list", action="store_true", help="list the checks and exit")
    p.add_argument("--script", help="map script (default: MAP_DIR/war3map.j or MAP_DIR/Scripts/war3map.j)")
    p.add_argument("--target", choices=("reforged", "legacy"), default="reforged",
                   help="UnitUI 'file' column rule: forbidden for reforged, required for legacy (1.26-1.28)")
    p.add_argument("--common-j", help="common.j for native arity and pjass (default: tools/jass/common.j)")
    p.add_argument("--blizzard-j", help="Blizzard.j for pjass and sleep detection (default: tools/jass/Blizzard.j)")
    p.add_argument("--pjass", help="pjass binary (default: tools/jass/pjass)")
    p.add_argument("--pjass-arg", action="append", metavar="ARG", help="extra pjass option, e.g. +filter (repeatable)")
    p.add_argument("--native-prefix", default="Blz", help="natives to arity-check by name prefix; '' = all (default Blz)")
    p.add_argument("--allow-ability", action="append", metavar="ID", help="ability id to treat as defined (repeatable)")
    p.add_argument("--ability-whitelist", metavar="FILE", help="file with allowed ability ids (comma/space/line separated)")
    p.add_argument("--sleep-func", action="append", metavar="NAME",
                   help="extra function that sleeps, e.g. a PolledWait wrapper (repeatable)")
    p.add_argument("--skip", action="append", metavar="CHECK", help="skip a check (repeatable)")
    p.add_argument("--only", action="append", metavar="CHECK", help="run only these checks (repeatable)")
    p.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    p.add_argument("--max-findings", type=int, default=10, help="findings printed per check (default 10)")
    p.set_defaults(func=cmd_check)
