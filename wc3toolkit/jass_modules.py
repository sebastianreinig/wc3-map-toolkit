"""Keep separate JASS module files merged into war3map.j between marker comments.

A module is a *.j file with up to two sections:

    // === MODULE GLOBALS ===
    integer MyCounter = 0
    // === END MODULE GLOBALS ===

    // === MODULE FUNCTIONS ===
    function MyFeature_Init takes nothing returns nothing
    endfunction
    // === END MODULE FUNCTIONS ===

war3map.j needs two marker pairs, one inside the globals block and one where
the module functions should go (before the first function that calls them):

    // >>> JASS_MODULES_GLOBALS_START >>>
    // <<< JASS_MODULES_GLOBALS_END <<<
    ...
    // >>> JASS_MODULES_FUNCTIONS_START >>>
    // <<< JASS_MODULES_FUNCTIONS_END <<<

Modules are merged in file-name order (prefix them 01_, 02_, ...). Everything
between the markers is generated; edit the module files, not that region.
"""

import difflib
import glob
import os
import re

GLOBALS_SECTION = ("// === MODULE GLOBALS ===", "// === END MODULE GLOBALS ===")
FUNCTIONS_SECTION = ("// === MODULE FUNCTIONS ===", "// === END MODULE FUNCTIONS ===")


class ModuleError(Exception):
    pass


def markers(prefix="JASS_MODULES"):
    return {
        "globals": ("// >>> %s_GLOBALS_START >>>" % prefix, "// <<< %s_GLOBALS_END <<<" % prefix),
        "functions": ("// >>> %s_FUNCTIONS_START >>>" % prefix, "// <<< %s_FUNCTIONS_END <<<" % prefix),
    }


def _extract_section(text, start_tag, end_tag, module_name):
    pat = re.compile(r"^%s\s*\n(.*?)^%s\s*$" % (re.escape(start_tag), re.escape(end_tag)),
                     flags=re.MULTILINE | re.DOTALL)
    m = pat.search(text)
    if not m:
        return ""
    body = m.group(1).strip("\n")
    if not body.strip():
        return ""
    return "    // -- Module: %s --\n%s" % (module_name, body)


def collect_modules(modules_dir):
    """Return (names, globals_payload, functions_payload) with LF line endings."""
    names, g_blocks, f_blocks = [], [], []
    for path in sorted(glob.glob(os.path.join(modules_dir, "*.j"))):
        name = os.path.basename(path)
        with open(path, "rb") as f:
            text = f.read().decode("latin-1").replace("\r\n", "\n")
        g = _extract_section(text, GLOBALS_SECTION[0], GLOBALS_SECTION[1], name)
        fn = _extract_section(text, FUNCTIONS_SECTION[0], FUNCTIONS_SECTION[1], name)
        if g:
            g_blocks.append(g)
        if fn:
            f_blocks.append(fn)
        names.append(name)
    return names, "\n".join(g_blocks), "\n\n".join(f_blocks)


def _replace_block(text, start_marker, end_marker, payload, newline):
    pat = re.compile(r"(^[ \t]*%s[ \t]*%s)(?:.*?%s)?([ \t]*%s)" % (
        re.escape(start_marker), re.escape(newline), re.escape(newline), re.escape(end_marker)),
        flags=re.DOTALL | re.MULTILINE)
    if len(pat.findall(text)) != 1:
        raise ModuleError("expected exactly one marker pair %r .. %r in the script" % (start_marker, end_marker))
    body = payload.replace("\n", newline) + newline if payload else ""
    return pat.sub(lambda m: m.group(1) + body + m.group(2), text, count=1)


def merge(script_path, modules_dir, prefix="JASS_MODULES"):
    """Return (original_text, merged_text, module_names). Bytes are kept as latin-1."""
    if not os.path.isdir(modules_dir):
        raise ModuleError("modules directory not found: %s" % modules_dir)
    names, g_payload, f_payload = collect_modules(modules_dir)
    if not names:
        raise ModuleError("no *.j module files in %s" % modules_dir)
    with open(script_path, "rb") as f:
        original = f.read().decode("latin-1")
    newline = "\r\n" if "\r\n" in original else "\n"
    mk = markers(prefix)
    merged = _replace_block(original, mk["globals"][0], mk["globals"][1], g_payload, newline)
    merged = _replace_block(merged, mk["functions"][0], mk["functions"][1], f_payload, newline)
    return original, merged, names


def cmd_merge(args):
    original, merged, names = merge(args.script, args.modules_dir, args.prefix)
    if merged != original:
        with open(args.script, "wb") as f:
            f.write(merged.encode("latin-1"))
        print("[OK] updated %s from %d module(s): %s" % (args.script, len(names), ", ".join(names)))
    else:
        print("[OK] %s already up to date with %d module(s)" % (args.script, len(names)))
    return 0


def cmd_check(args):
    original, merged, names = merge(args.script, args.modules_dir, args.prefix)
    if merged == original:
        print("[OK] %s is in sync with %d module(s): %s" % (args.script, len(names), ", ".join(names)))
        return 0
    print("[DIFF] %s is out of sync with %s (run 'modules merge')" % (args.script, args.modules_dir))
    diff = list(difflib.unified_diff(original.splitlines(), merged.splitlines(),
                                     "war3map.j", "war3map.j (merged)", n=1, lineterm=""))
    for line in diff[:args.max_diff]:
        print(line)
    if len(diff) > args.max_diff:
        print("... %d more diff lines" % (len(diff) - args.max_diff))
    return 1


def register(subparsers):
    p = subparsers.add_parser("modules", help="merge JASS module files into war3map.j between markers")
    sub = p.add_subparsers(dest="modules_cmd", metavar="COMMAND")
    sub.required = True
    for name, func, text in (("merge", cmd_merge, "write merged modules into the script"),
                             ("check", cmd_check, "exit 1 if the script is out of sync (read-only)")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("--modules-dir", required=True, help="directory with *.j module files")
        sp.add_argument("--script", required=True, help="war3map.j containing the marker comments")
        sp.add_argument("--prefix", default="JASS_MODULES", help="marker prefix (default JASS_MODULES)")
        if name == "check":
            sp.add_argument("--max-diff", type=int, default=40, help="diff lines to show (default 40)")
        sp.set_defaults(func=func)
