"""Read-only index over a JASS map script (war3map.j) and optional object data.

* FourCC rawcode <-> 32-bit integer conversion ('hfoo' == 1751543663)
* function and global lookup with line ranges, callers and callees
* call trees and a "hot path" listing (combat events, periodic timers,
  group/location/effect allocation, order-issuing functions)
"""

import os
import re

from .slk import parse_slk, slk_files_in, txt_files_in
from .textfiles import display, parse_ini_sections, parse_wts

KEYWORDS = {"if", "elseif", "and", "or", "not", "return", "set", "call", "then", "loop", "exitwhen",
            "local", "function", "takes", "returns", "nothing", "array", "constant", "debug"}
_STRING_RE = re.compile(r'"(?:\\.|[^"\\])*"')
_FUNC_RE = re.compile(r"^\s*(constant\s+)?function\s+(\w+)\s+takes\s+(.+?)\s+returns\s+(\w+)")
_NATIVE_RE = re.compile(r"^\s*(constant\s+)?native\s+(\w+)\s+takes\s+(.+?)\s+returns\s+(\w+)")
_GLOBAL_RE = re.compile(r"^(constant\s+)?(\w+)\s+(array\s+)?(\w+)(?:\s*=\s*(.+))?$")
_CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_REF_RE = re.compile(r"\bfunction\s+([A-Za-z_]\w*)")
_EXEC_RE = re.compile(r'\bExecuteFunc\s*\(\s*"(\w+)"')


def fourcc_to_int(code):
    """'hfoo' -> 1751543663."""
    clean = code.strip()
    if len(clean) == 6 and clean[0] in "'\"" and clean[-1] == clean[0]:
        clean = clean[1:-1]
    if len(clean) != 4 or any(ord(ch) < 0x20 or ord(ch) > 0xFF for ch in clean):
        raise ValueError("invalid FourCC: %r" % code)
    return int.from_bytes(clean.encode("latin-1"), "big")


def int_to_fourcc(num):
    """1751543663 -> 'hfoo', or None if the bytes are not printable ASCII."""
    if not 0 <= num <= 0xFFFFFFFF:
        return None
    raw = num.to_bytes(4, "big")
    if all(0x21 <= b <= 0x7E for b in raw):
        return raw.decode("latin-1")
    return None


def strip_strings_and_comments(line):
    """Replace string literals with "" and drop // comments."""
    return re.sub(r"//.*", "", _STRING_RE.sub('""', line))


def param_count(takes):
    takes = takes.strip()
    return 0 if takes == "nothing" else len([p for p in takes.split(",") if p.strip()])


class JassIndex(object):
    """Line, function, global and call-graph index over one JASS file."""

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as f:
            self.lines = f.read().decode("latin-1").split("\n")
        self.lines = [l[:-1] if l.endswith("\r") else l for l in self.lines]
        self.clean = [strip_strings_and_comments(l) for l in self.lines]
        self.globals_blocks = []   # [(start, end)]
        self.globals = {}          # name -> info (first declaration)
        self.global_decls = []     # every declaration, for duplicate checks
        self.functions = []
        self.funcs_by_name = {}
        self.natives = {}
        self._graph = None
        self._parse()

    def _parse(self):
        in_globals = False
        block_start = None
        cur = None
        for idx, clean in enumerate(self.clean, 1):
            s = clean.strip()
            if s == "globals":
                in_globals, block_start = True, idx
                continue
            if s == "endglobals":
                in_globals = False
                self.globals_blocks.append((block_start, idx))
                continue
            if in_globals:
                m = _GLOBAL_RE.match(s)
                if s and m:
                    is_const, gtype, is_arr, name, init = m.groups()
                    info = {"line": idx, "constant": bool(is_const), "type": gtype, "array": bool(is_arr),
                            "name": name, "init": init.strip() if init else None,
                            "raw": self.lines[idx - 1].strip()}
                    self.global_decls.append(info)
                    self.globals.setdefault(name, info)
                continue
            m_n = _NATIVE_RE.match(clean)
            if m_n:
                self.natives[m_n.group(2)] = {"line": idx, "takes": m_n.group(3), "returns": m_n.group(4),
                                              "argc": param_count(m_n.group(3))}
                continue
            m_f = _FUNC_RE.match(clean)
            if m_f:
                cur = {"name": m_f.group(2), "sig": "takes %s returns %s" % (m_f.group(3), m_f.group(4)),
                       "start": idx, "end": idx}
            elif cur is not None and re.match(r"^\s*endfunction\b", clean):
                cur["end"] = idx
                self.functions.append(cur)
                self.funcs_by_name.setdefault(cur["name"], cur)
                cur = None

    def in_globals(self, lineno):
        return any(a <= lineno <= b for a, b in self.globals_blocks)

    def enclosing_func(self, lineno):
        lo, hi = 0, len(self.functions) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            fn = self.functions[mid]
            if fn["start"] <= lineno <= fn["end"]:
                return fn["name"]
            if lineno < fn["start"]:
                hi = mid - 1
            else:
                lo = mid + 1
        return "<globals>" if self.in_globals(lineno) else "<top>"

    def search(self, regex, limit=None):
        hits = []
        for idx, raw in enumerate(self.lines, 1):
            if regex.search(raw):
                hits.append((idx, self.enclosing_func(idx), raw.strip()))
                if limit and len(hits) >= limit:
                    break
        return hits

    def body_edges(self, fn):
        """Return [(name, kind, lineno)] for calls ("call"), code pointers ("ref") and ExecuteFunc ("exec")."""
        edges = []
        for idx in range(fn["start"] + 1, fn["end"] + 1):
            clean = self.clean[idx - 1]
            for m in _CALL_RE.finditer(clean):
                if m.group(1) not in KEYWORDS:
                    edges.append((m.group(1), "call", idx))
            for m in _REF_RE.finditer(clean):
                edges.append((m.group(1), "ref", idx))
            for m in _EXEC_RE.finditer(self.lines[idx - 1]):
                edges.append((m.group(1), "exec", idx))
        return edges

    def graph(self):
        """{function: [(callee, kind, line)]} including calls to natives / Blizzard.j functions."""
        if self._graph is None:
            self._graph = {fn["name"]: self.body_edges(fn) for fn in self.functions}
        return self._graph

    def callers(self, name):
        out = []
        for caller, edges in self.graph().items():
            for callee, kind, line in edges:
                if callee == name:
                    out.append((caller, kind, line))
        return out


class ObjectDatabase(object):
    """SLK tables and .txt sections from a Units directory, for naming rawcodes."""

    KIND_BY_TABLE = {
        "unitbalance.slk": "Unit", "unitdata.slk": "Unit", "unitui.slk": "Unit",
        "unitweapons.slk": "Unit", "unitabilities.slk": "Unit", "abilitydata.slk": "Ability",
        "abilitybuffdata.slk": "Buff", "upgradedata.slk": "Upgrade", "itemdata.slk": "Item",
        "destructabledata.slk": "Destructable",
    }
    SUMMARY_COLUMNS = {
        "unitbalance.slk": ["HP", "def", "defType", "goldcost", "lumbercost", "fmade", "fused", "level"],
        "unitweapons.slk": ["dmgplus1", "dice1", "sides1", "atkType1", "cool1", "rangeN1", "Farea1", "Harea1"],
        "unitabilities.slk": ["abilList", "heroAbilList", "auto"],
        "unitdata.slk": ["race", "prio", "movetp", "spd"],
        "abilitydata.slk": ["code", "levels", "Cool1", "Cost1", "DataA1", "DataB1", "Dur1", "targs1"],
        "upgradedata.slk": ["base1", "mod1", "maxlevel"],
    }

    def __init__(self, units_dir, wts_path=None):
        self.wts = parse_wts(wts_path)
        self.tables = {}
        for path in slk_files_in(units_dir):
            parsed = parse_slk(path)
            rows = {}
            for y, row in parsed["rows"].items():
                if y == 1:
                    continue
                rid = row.get(1, "").strip('"')
                if rid:
                    rows[rid] = {parsed["headers"].get(x, "X%d" % x): v.strip('"') for x, v in row.items()}
            self.tables[os.path.basename(path)] = rows
        self.txt = {}
        for path in txt_files_in(units_dir):
            for sid, fields in parse_ini_sections(path, self.wts).items():
                merged = self.txt.setdefault(sid, {})
                for key, value in fields.items():
                    merged.setdefault(key, value)

    def describe(self, rid):
        kind = None
        for table, rows in self.tables.items():
            if rid in rows:
                kind = self.KIND_BY_TABLE.get(table.lower(), "Object")
                break
        fields = self.txt.get(rid)
        if kind is None and fields is None:
            return None
        fields = fields or {}
        name = fields.get("Name") or fields.get("Propernames") or fields.get("Bufftip") or fields.get("Tip") or ""
        suffix = fields.get("EditorSuffix", "")
        return kind or "Object", display(("%s %s" % (name, suffix)).strip() or "(unnamed)")

    def summaries(self, rid):
        out = []
        for table, rows in sorted(self.tables.items()):
            row = rows.get(rid)
            if not row:
                continue
            cols = [c for c in self.SUMMARY_COLUMNS.get(table.lower(), []) if c in row]
            if not cols:
                cols = [c for c in row if row.get(c) and c != list(row)[0]][:8]
            out.append((table, ", ".join("%s=%s" % (c, display(row[c])) for c in cols)))
        return out


# --- CLI commands -------------------------------------------------------------


def _db(args):
    if not getattr(args, "units_dir", None):
        return None
    wts = args.wts
    if wts is None:
        guess = os.path.join(os.path.dirname(os.path.abspath(args.units_dir)), "war3map.wts")
        wts = guess if os.path.isfile(guess) else None
    return ObjectDatabase(args.units_dir, wts)


def _rawcode_regex(rid):
    return re.compile(r"(?:\b%d\b|'%s')" % (fourcc_to_int(rid), re.escape(rid)))


def _print_entity(rid, db, jass, limit):
    info = db.describe(rid) if db else None
    label = " (%s: %s)" % info if info else ""
    print("'%s' == %d%s" % (rid, fourcc_to_int(rid), label))
    if db:
        for table, summary in db.summaries(rid):
            print("  [%s] %s" % (table, summary))
    if jass:
        hits = jass.search(_rawcode_regex(rid), limit=limit)
        capped = " (first %d)" % limit if limit and len(hits) >= limit else ""
        print("  script hits: %d%s" % (len(hits), capped))
        for line, fn, text in hits:
            print("    L%d (%s): %s" % (line, fn, display(text)))


def cmd_lookup(args):
    db = _db(args)
    jass = JassIndex(args.script) if args.script else None
    status = 0
    for query in args.queries:
        q = query.strip().strip("'\"")
        if re.fullmatch(r"\d+", q):
            rid = int_to_fourcc(int(q))
            if rid is None:
                print("%s does not decode to a printable FourCC" % q)
                status = 1
                continue
            print("%s -> '%s'" % (q, rid))
            _print_entity(rid, db, jass, args.limit)
        elif len(q) == 4:
            _print_entity(q, db, jass, args.limit)
        elif db:
            needle = q.lower()
            matches = []
            for rid, fields in db.txt.items():
                if len(rid) != 4:
                    continue
                hay = " ".join([rid] + [fields.get(k, "") for k in ("Name", "Propernames", "EditorSuffix", "Tip", "Bufftip")])
                if needle in display(hay).lower():
                    matches.append(rid)
            matches.sort()
            print("name matches for %r: %d" % (query, len(matches)))
            for rid in matches[:args.limit or 30]:
                kind, name = db.describe(rid)
                hits = len(jass.search(_rawcode_regex(rid))) if jass else "-"
                print("  [%-7s] '%s' %10d  script hits: %-4s %s" % (kind, rid, fourcc_to_int(rid), hits, name))
        else:
            print("%r is not a FourCC or integer (pass --units-dir to search by name)" % query)
            status = 1
    return status


def cmd_func(args):
    jass = JassIndex(args.script)
    fn = jass.funcs_by_name.get(args.pattern)
    if fn:
        print("function %s %s  [L%d-L%d, %d lines]" % (fn["name"], fn["sig"], fn["start"], fn["end"],
                                                       fn["end"] - fn["start"] + 1))
        seen = []
        for callee, kind, _ in jass.graph()[fn["name"]]:
            if callee in jass.funcs_by_name and callee != fn["name"] and callee not in [s[0] for s in seen]:
                seen.append((callee, kind))
        print("  calls / references (%d):" % len(seen))
        for callee, kind in seen:
            print("    -> %s (L%d)%s" % (callee, jass.funcs_by_name[callee]["start"], "" if kind == "call" else " [%s]" % kind))
        callers = jass.callers(fn["name"])
        print("  callers / bindings (%d):" % len(callers))
        for caller, kind, line in callers:
            print("    <- L%d (%s) [%s]: %s" % (line, caller, kind, display(jass.lines[line - 1].strip())))
        return 0
    rx = re.compile(args.pattern, re.IGNORECASE)
    matched = [f for f in jass.functions if rx.search(f["name"])]
    print("functions matching /%s/i: %d" % (args.pattern, len(matched)))
    for f in matched[:args.limit]:
        print("  %-32s L%d-L%d (%d lines) %s" % (f["name"], f["start"], f["end"], f["end"] - f["start"] + 1, f["sig"]))
    return 0 if matched else 1


def cmd_calls(args):
    jass = JassIndex(args.script)
    if args.name not in jass.funcs_by_name:
        print("function %s not found" % args.name)
        return 1
    if args.callers:
        children = {}
        for caller, edges in jass.graph().items():
            for callee, kind, _ in edges:
                if callee in jass.funcs_by_name:
                    children.setdefault(callee, [])
                    if (caller, kind) not in children[callee]:
                        children[callee].append((caller, kind))
    else:
        children = {}
        for name, edges in jass.graph().items():
            lst = children.setdefault(name, [])
            for callee, kind, _ in edges:
                if callee in jass.funcs_by_name and callee != name and (callee, kind) not in lst:
                    lst.append((callee, kind))

    arrow = "<-" if args.callers else "->"
    print(args.name)

    def walk(name, depth, path):
        if depth > args.depth:
            return
        for child, kind in children.get(name, []):
            tag = "" if kind == "call" else " [%s]" % kind
            loop = " (cycle)" if child in path else ""
            print("%s%s %s%s%s" % ("  " * depth, arrow, child, tag, loop))
            if not loop:
                walk(child, depth + 1, path | {child})

    walk(args.name, 1, {args.name})
    return 0


def cmd_global(args):
    jass = JassIndex(args.script)
    g = jass.globals.get(args.pattern)
    if g:
        decl = "%s%s%s %s" % ("constant " if g["constant"] else "", g["type"], " array" if g["array"] else "", g["name"])
        print("%s%s  [L%d]" % (decl, " = %s" % g["init"] if g["init"] else "", g["line"]))
        name_re = re.compile(r"\b%s\b" % re.escape(g["name"]))
        set_re = re.compile(r"^\s*set\s+%s(?:\s|\[|=)" % re.escape(g["name"]))
        hits = []
        for idx, clean in enumerate(jass.clean, 1):
            if jass.in_globals(idx) or not name_re.search(clean):
                continue
            hits.append((idx, jass.enclosing_func(idx), "WRITE" if set_re.match(clean) else "READ ",
                         jass.lines[idx - 1].strip()))
        print("  references: %d (showing up to %d)" % (len(hits), args.limit))
        for line, fn, rw, text in hits[:args.limit]:
            print("    [%s] L%d (%s): %s" % (rw, line, fn, display(text)))
        return 0
    rx = re.compile(args.pattern, re.IGNORECASE)
    matched = [d for d in jass.globals.values() if rx.search(d["name"]) or rx.search(d["raw"])]
    print("globals matching /%s/i: %d" % (args.pattern, len(matched)))
    for d in matched[:args.limit]:
        print("  L%d: %s" % (d["line"], display(d["raw"])))
    return 0 if matched else 1


def cmd_hotpaths(args):
    jass = JassIndex(args.script)
    clean = jass.clean

    print("=== Combat event registrations ===")
    for event in ("EVENT_PLAYER_UNIT_ATTACKED", "EVENT_PLAYER_UNIT_DAMAGED", "EVENT_PLAYER_UNIT_DAMAGING",
                  "EVENT_UNIT_DAMAGED", "EVENT_UNIT_DAMAGING", "EVENT_UNIT_ATTACKED"):
        hits = [(i, jass.enclosing_func(i), jass.lines[i - 1].strip())
                for i, c in enumerate(clean, 1) if re.search(r"\b%s\b" % event, c)]
        if hits:
            print("  %s: %d" % (event, len(hits)))
            for line, fn, text in hits:
                print("    L%d (%s): %s" % (line, fn, display(text)))

    print("\n=== Periodic timers (fastest first) ===")
    timers = []
    for i, c in enumerate(clean, 1):
        m1 = re.search(r"TimerStart\s*\([^,]+,\s*([^,]+?)\s*,\s*true\s*,\s*([^)]+)\)", c)
        if m1:
            timers.append((m1.group(1), "TimerStart", i, m1.group(2).strip()))
        m2 = re.search(r"TriggerRegisterTimerEvent(?:Periodic)?\s*\([^,]+,\s*([^,)]+?)\s*(?:,\s*true\s*)?\)", c)
        if m2 and ("Periodic" in c or re.search(r",\s*true\s*\)", c)):
            timers.append((m2.group(1), "TimerEvent", i, "-"))

    def period(item):
        try:
            return (0, float(item[0]))
        except ValueError:
            return (1, 0.0)

    timers.sort(key=period)
    print("  total: %d" % len(timers))
    for value, kind, line, cb in timers:
        p = period((value,))
        fast = " [<=0.10s]" if p[0] == 0 and p[1] <= 0.10 else ""
        print("    %8ss  %-10s L%d (%s) -> %s%s" % (value, kind, line, jass.enclosing_func(line), cb, fast))

    print("\n=== Allocations ===")
    def count(pattern):
        rx = re.compile(pattern)
        return sum(1 for c in clean if rx.search(c))
    print("  CreateGroup: %d | DestroyGroup: %d" % (count(r"\bCreateGroup\s*\("), count(r"\bDestroyGroup\s*\(")))
    print("  Location(): %d | RemoveLocation: %d" % (
        count(r"\b(Location|GetUnitLoc|GetSpellTargetLoc|GetOrderPointLoc|GetRectCenter)\s*\("),
        count(r"\bRemoveLocation\s*\(")))
    print("  AddSpecialEffect*: %d | DestroyEffect: %d" % (
        count(r"\bAddSpecialEffect\w*\s*\("), count(r"\bDestroyEffect\s*\(")))
    print("  CreateTextTag: %d | CreateTimer: %d | DestroyTimer: %d" % (
        count(r"\bCreateTextTag\s*\("), count(r"\bCreateTimer\s*\("), count(r"\bDestroyTimer\s*\(")))
    non_main = [(i, jass.enclosing_func(i)) for i, c in enumerate(clean, 1)
                if re.search(r"\bCreateGroup\s*\(", c) and jass.enclosing_func(i) != "main"]
    if non_main:
        print("  CreateGroup outside main (%d):" % len(non_main))
        for line, fn in non_main[:args.limit]:
            print("    L%d (%s)" % (line, fn))

    print("\n=== Functions issuing the most orders ===")
    orders = {}
    for i, c in enumerate(clean, 1):
        n = len(re.findall(r"\bIssue\w*Order\w*\s*\(", c))
        if n:
            fn = jass.enclosing_func(i)
            orders[fn] = orders.get(fn, 0) + n
    for fn, n in sorted(orders.items(), key=lambda kv: -kv[1])[:10]:
        f = jass.funcs_by_name.get(fn)
        print("  %4dx %s%s" % (n, fn, " (L%d-L%d)" % (f["start"], f["end"]) if f else ""))
    return 0


def register(subparsers):
    p = subparsers.add_parser("jass", help="FourCC conversion and read-only war3map.j index")
    sub = p.add_subparsers(dest="jass_cmd", metavar="COMMAND")
    sub.required = True

    def script_arg(sp, required=True):
        sp.add_argument("--script", required=required, help="path to war3map.j")

    p_lu = sub.add_parser("lookup", help="FourCC <-> integer, object names, script hits")
    p_lu.add_argument("queries", nargs="+", help="FourCC (hfoo), integer (1751543663) or a name (with --units-dir)")
    script_arg(p_lu, required=False)
    p_lu.add_argument("--units-dir", help="<map>/Units directory with .slk/.txt object data")
    p_lu.add_argument("--wts", help="war3map.wts for TRIGSTR names (default: next to the Units directory)")
    p_lu.add_argument("--limit", type=int, default=40, help="max script hits per rawcode (default 40)")
    p_lu.set_defaults(func=cmd_lookup)

    p_fn = sub.add_parser("func", help="function definition, callees and callers (exact name or regex)")
    p_fn.add_argument("pattern")
    script_arg(p_fn)
    p_fn.add_argument("--limit", type=int, default=60)
    p_fn.set_defaults(func=cmd_func)

    p_ca = sub.add_parser("calls", help="call tree of a function")
    p_ca.add_argument("name")
    script_arg(p_ca)
    p_ca.add_argument("--depth", type=int, default=2, help="tree depth (default 2)")
    p_ca.add_argument("--callers", action="store_true", help="show who calls the function instead")
    p_ca.set_defaults(func=cmd_calls)

    p_gl = sub.add_parser("global", help="global declaration and READ/WRITE references (exact name or regex)")
    p_gl.add_argument("pattern")
    script_arg(p_gl)
    p_gl.add_argument("--limit", type=int, default=120)
    p_gl.set_defaults(func=cmd_global)

    p_hp = sub.add_parser("hotpaths", help="combat events, periodic timers, allocations, order spam")
    script_arg(p_hp)
    p_hp.add_argument("--limit", type=int, default=40)
    p_hp.set_defaults(func=cmd_hotpaths)
