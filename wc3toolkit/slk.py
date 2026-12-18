"""Read and edit SYLK (.slk) object data tables without breaking Warcraft III.

Warcraft III stores SLK-based object data in files such as Units\\UnitData.slk
or Units\\AbilityData.slk. Two details matter when editing them:

* The bounds record ``B;Y<rows>;X<cols>;D0 0 <rows-1> <cols-1>`` must cover
  every cell. The loader pre-allocates rows from ``B;Y``. A cell outside the
  bounds (for example a row appended by a script) can make the game hang
  silently while loading the map.
* The file must keep Windows CRLF line endings.

Edits work line by line: only the lines of the edited row and the bounds
record change, every other line keeps its exact bytes.
"""

import difflib
import os
import re

from .textfiles import display, parse_ini_sections, read_lines, unique_files, write_lines_crlf


class SlkError(Exception):
    pass


_Y_RE = re.compile(r";Y(\d+)")
_X_RE = re.compile(r";X(\d+)")
_D_RE = re.compile(r";D(\d+) (\d+) (\d+) (\d+)")


def split_cell(line):
    """Split a ``C;`` record into (fields, value). value is None without a K field."""
    idx = line.find(";K")
    if idx < 0:
        return line, None
    return line[:idx], line[idx + 2:]


def parse_bounds(line):
    """Parse a ``B;`` record into (rows, cols, d_tuple_or_None), or None if malformed."""
    m_y = _Y_RE.search(line)
    m_x = _X_RE.search(line)
    if not (m_y and m_x):
        return None
    m_d = _D_RE.search(line)
    d = tuple(int(v) for v in m_d.groups()) if m_d else None
    return int(m_y.group(1)), int(m_x.group(1)), d


def bounds_line(rows, cols):
    return "B;Y%d;X%d;D0 0 %d %d" % (rows, cols, rows - 1, cols - 1)


def parse_slk_lines(lines, name=""):
    """Parse SYLK lines into a dict with headers, rows and bounds information.

    SYLK keeps a cursor: ;Y and ;X on C (cell) and F (format) records move it,
    and a record without ;Y or ;X uses the current cursor value. Tables saved
    by spreadsheet tools contain sequences such as ``F;SM73;Y12;X1`` followed
    by ``C;K"A000"``, so the cursor must be tracked across both record types.
    """
    headers = {}
    col_to_x = {}
    rows = {}
    cell_line = {}   # (y, x) -> line index of the C record holding that value
    row_lines = {}   # y -> line indexes of C/F records positioned in that row
    max_y = 0
    max_x = 0
    b_idx = None
    b_dims = None
    cur_y = 0
    cur_x = 0
    cells = 0
    cells_with_y = 0
    cursor_records = False

    for idx, line in enumerate(lines):
        if line.startswith("B;"):
            b_idx = idx
            b_dims = parse_bounds(line)
            continue
        if line.startswith("C;"):
            fields, value = split_cell(line)
        elif line.startswith("F;"):
            fields, value = line, None
        else:
            continue
        m_y = _Y_RE.search(fields)
        m_x = _X_RE.search(fields)
        if m_y:
            cur_y = int(m_y.group(1))
        if m_x:
            cur_x = int(m_x.group(1))
        if cur_y > 0:
            row_lines.setdefault(cur_y, []).append(idx)
        if line[0] == "F":
            if m_y or m_x:
                cursor_records = True
            continue
        cells += 1
        if m_y:
            cells_with_y += 1
        if not m_x:
            cursor_records = True
        max_y = max(max_y, cur_y)
        max_x = max(max_x, cur_x)
        if value is not None and cur_x > 0:
            if cur_y == 1:
                hname = value.strip('"')
                headers[cur_x] = hname
                col_to_x.setdefault(hname, cur_x)
            rows.setdefault(cur_y, {})[cur_x] = value
            cell_line[(cur_y, cur_x)] = idx

    return {
        "name": name,
        "lines": lines,
        "headers": headers,
        "col_to_x": col_to_x,
        "rows": rows,
        "cell_line": cell_line,
        "row_lines": row_lines,
        "max_y": max_y,
        "max_x": max_x,
        "b_idx": b_idx,
        "b_dims": b_dims,
        "cursor_records": cursor_records,
        # Some tables (UnitUI.slk) repeat ;Y on every cell; keep that style when writing.
        "always_y": cells > 0 and cells == cells_with_y,
    }


def parse_slk(path):
    return parse_slk_lines(read_lines(path), os.path.basename(path))


def bounds_problem(parsed):
    """Return a description if the B; record does not cover all cells, else None."""
    name = parsed.get("name") or "table"
    if parsed["b_idx"] is None:
        return "%s: missing B;Y<rows>;X<cols> bounds record" % name
    if parsed["b_dims"] is None:
        return "%s: malformed bounds record %r" % (name, parsed["lines"][parsed["b_idx"]])
    rows, cols, d = parsed["b_dims"]
    if rows < parsed["max_y"] or cols < parsed["max_x"]:
        return "%s: bounds B;Y%d;X%d are smaller than the largest cell C;Y%d;X%d" % (
            name, rows, cols, parsed["max_y"], parsed["max_x"])
    if d is not None and d != (0, 0, rows - 1, cols - 1):
        return "%s: D record 'D%d %d %d %d' does not match B;Y%d;X%d (expected D0 0 %d %d)" % (
            name, d[0], d[1], d[2], d[3], rows, cols, rows - 1, cols - 1)
    return None


def format_value(raw):
    """Format a CLI value as a SYLK K value (numbers and TRUE/FALSE stay bare)."""
    if raw in ("TRUE", "FALSE"):
        return raw
    if re.fullmatch(r"-?\d+(?:\.\d+)?", raw):
        return raw
    if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
        return raw
    return '"%s"' % raw.replace('"', '""')


def format_cell(y, x, value, with_y):
    if with_y:
        return "C;Y%d;X%d;K%s" % (y, x, value)
    return "C;X%d;K%s" % (x, value)


def find_row(parsed, row_id):
    """Return (y, {x: raw_value}) for the row whose first column equals row_id."""
    for y in sorted(parsed["rows"]):
        if y == 1:
            continue
        row = parsed["rows"][y]
        if row.get(1, "").strip('"') == row_id:
            return y, row
    return None, None


def row_ids(parsed):
    return [row.get(1, "").strip('"') for y, row in sorted(parsed["rows"].items()) if y != 1]


def _with_bounds(lines, b_idx, rows, cols):
    """Grow (never shrink) the bounds record so it covers rows x cols."""
    lines = list(lines)
    if b_idx is None:
        insert_at = 1 if lines and lines[0].startswith("ID;") else 0
        lines.insert(insert_at, bounds_line(rows, cols))
        return lines
    old = parse_bounds(lines[b_idx])
    if old:
        rows = max(rows, old[0])
        cols = max(cols, old[1])
    lines[b_idx] = bounds_line(rows, cols)
    return lines


def _row_cells(row, y, always_y):
    return [format_cell(y, x, row[x], always_y or pos == 0) for pos, x in enumerate(sorted(row))]


def plan_set(parsed, row_id, assignments):
    """Return the new lines after applying col=value assignments to one row."""
    target_y, row = find_row(parsed, row_id)
    if target_y is None:
        raise SlkError("row '%s' not found in %s" % (row_id, parsed["name"]))

    updates = {}
    for item in assignments:
        if "=" not in item:
            raise SlkError("invalid assignment %r, expected column=value" % item)
        col, raw = item.split("=", 1)
        if col not in parsed["col_to_x"]:
            raise SlkError("unknown column '%s' in %s" % (col, parsed["name"]))
        updates[parsed["col_to_x"][col]] = format_value(raw)

    lines = parsed["lines"]
    row_idx = parsed["row_lines"].get(target_y, [])
    if not row_idx:
        raise SlkError("could not locate the cells of row '%s'" % row_id)
    start, end = row_idx[0], row_idx[-1]
    simple = end - start + 1 == len(row_idx)
    for line in lines[start:end + 1]:
        fields, value = split_cell(line)
        if not line.startswith("C;") or value is None or not _X_RE.search(fields):
            simple = False

    if not simple:
        # The row relies on F records or the SYLK cursor (cells without ;X).
        # Rewriting it could shift other cells, so only edit existing cells in place.
        new_lines = list(lines)
        for x, value in updates.items():
            idx = parsed["cell_line"].get((target_y, x))
            if idx is None:
                raise SlkError("row '%s' uses cursor-positioned SYLK records; this tool can only change "
                               "existing cells there, and column '%s' has no cell" % (row_id, parsed["headers"][x]))
            fields, _ = split_cell(lines[idx])
            new_lines[idx] = "%s;K%s" % (fields, value)
        return _with_bounds(new_lines, parsed["b_idx"], parsed["max_y"], parsed["max_x"])

    new_row = dict(row)
    new_row.update(updates)
    new_lines = lines[:start] + _row_cells(new_row, target_y, parsed["always_y"]) + lines[end + 1:]
    return _with_bounds(new_lines, parsed["b_idx"], parsed["max_y"], max(parsed["max_x"], max(new_row)))


def plan_clone(parsed, src_id, dst_id, replace_columns=()):
    """Return the new lines after appending a copy of row src_id named dst_id."""
    src_y, src_row = find_row(parsed, src_id)
    if src_y is None:
        raise SlkError("source row '%s' not found in %s" % (src_id, parsed["name"]))
    dst_y, _ = find_row(parsed, dst_id)
    if dst_y is not None:
        raise SlkError("row '%s' already exists in %s (Y%d)" % (dst_id, parsed["name"], dst_y))

    new_y = parsed["max_y"] + 1
    cloned = dict(src_row)
    cloned[1] = '"%s"' % dst_id
    for col in replace_columns:
        x = parsed["col_to_x"].get(col)
        if x is not None and x in cloned:
            cloned[x] = cloned[x].replace(src_id, dst_id)

    lines = list(parsed["lines"])
    e_idx = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip() == "E"), None)
    if e_idx is None:
        raise SlkError("%s has no terminating 'E' record" % parsed["name"])
    lines = lines[:e_idx] + _row_cells(cloned, new_y, parsed["always_y"]) + lines[e_idx:]
    return _with_bounds(lines, parsed["b_idx"], new_y, max(parsed["max_x"], max(cloned))), src_y, new_y


def diff_lines(old, new, name):
    return "\n".join(difflib.unified_diff(old, new, name, name + " (new)", n=0, lineterm=""))


def slk_files_in(directory):
    names = sorted(fn for fn in os.listdir(directory) if fn.lower().endswith(".slk"))
    return unique_files([os.path.join(directory, fn) for fn in names])


def txt_files_in(directory):
    names = sorted(fn for fn in os.listdir(directory) if fn.lower().endswith(".txt"))
    return unique_files([os.path.join(directory, fn) for fn in names])


# --- CLI commands -------------------------------------------------------------


def cmd_inspect(args):
    paths = slk_files_in(args.path) if os.path.isdir(args.path) else [args.path]
    wanted = set(c.strip() for c in args.columns.split(",")) if args.columns else None
    found = False
    for path in paths:
        parsed = parse_slk(path)
        y, row = find_row(parsed, args.row_id)
        if row is None:
            if not os.path.isdir(args.path):
                print("[%s] row '%s' not found" % (parsed["name"], args.row_id))
            continue
        found = True
        pairs = []
        for x in sorted(row):
            header = parsed["headers"].get(x, "X%d" % x)
            if wanted is None or header in wanted:
                pairs.append("%s=%s" % (header, display(row[x])))
        print("[%s] Y%d, %d cells:" % (parsed["name"], y, len(row)))
        print("  " + ", ".join(pairs))
    if os.path.isdir(args.path) and not args.no_txt:
        for path in txt_files_in(args.path):
            section = parse_ini_sections(path).get(args.row_id)
            if section:
                found = True
                print("[%s]" % os.path.basename(path))
                for key, value in section.items():
                    if wanted is None or key in wanted:
                        print("  %s=%s" % (key, display(value)))
    if not found:
        print("row '%s' not found in %s" % (args.row_id, args.path))
        return 1
    return 0


def _write_or_show(path, old_lines, new_lines, dry_run):
    if dry_run:
        print(diff_lines(old_lines, new_lines, os.path.basename(path)))
        return
    write_lines_crlf(path, new_lines)


def cmd_set(args):
    parsed = parse_slk(args.file)
    new_lines = plan_set(parsed, args.row_id, args.assignments)
    _write_or_show(args.file, parsed["lines"], new_lines, args.dry_run)
    verb = "would update" if args.dry_run else "updated"
    print("[OK] %s %s row '%s': %s" % (verb, parsed["name"], args.row_id, ", ".join(args.assignments)))
    return 0


def cmd_clone(args):
    replace = [c.strip() for c in args.replace_in.split(",")] if args.replace_in else []
    if os.path.isdir(args.path):
        candidates = [p for p in slk_files_in(args.path) if find_row(parse_slk(p), args.src_id)[0] is not None]
        if args.tables:
            wanted = set(t.strip().lower() for t in args.tables.split(","))
            candidates = [p for p in candidates if os.path.basename(p).lower() in wanted]
        if not candidates:
            raise SlkError("row '%s' not found in any .slk file in %s" % (args.src_id, args.path))
    else:
        candidates = [args.path]

    # Plan every table first so a conflict aborts before anything is written.
    plans = []
    for path in candidates:
        parsed = parse_slk(path)
        new_lines, src_y, new_y = plan_clone(parsed, args.src_id, args.dst_id, replace)
        plans.append((path, parsed, new_lines, src_y, new_y))

    verb = "would clone" if args.dry_run else "cloned"
    for path, parsed, new_lines, src_y, new_y in plans:
        _write_or_show(path, parsed["lines"], new_lines, args.dry_run)
        print("[OK] %s: %s %s (Y%d) -> %s (Y%d)" % (parsed["name"], verb, args.src_id, src_y, args.dst_id, new_y))
    return 0


def register(subparsers):
    p = subparsers.add_parser("slk", help="inspect and edit SYLK (.slk) tables")
    sub = p.add_subparsers(dest="slk_cmd", metavar="COMMAND")
    sub.required = True

    p_in = sub.add_parser("inspect", help="show one row by ID (file, or every .slk/.txt in a directory)")
    p_in.add_argument("path", help=".slk file or a directory such as <map>/Units")
    p_in.add_argument("row_id", help="value of the first column, e.g. hfoo or AHbz")
    p_in.add_argument("--columns", help="comma-separated column names to show")
    p_in.add_argument("--no-txt", action="store_true", help="do not search .txt sections in a directory")
    p_in.set_defaults(func=cmd_inspect)

    p_set = sub.add_parser("set", help="set cells of one row by column name")
    p_set.add_argument("file", help=".slk file to edit in place")
    p_set.add_argument("row_id")
    p_set.add_argument("assignments", nargs="+", metavar="column=value")
    p_set.add_argument("--dry-run", action="store_true", help="print the diff, do not write")
    p_set.set_defaults(func=cmd_set)

    p_cl = sub.add_parser("clone", help="append a copy of a row under a new ID and grow B;Y")
    p_cl.add_argument("path", help=".slk file, or a directory (clones in every table that has the row)")
    p_cl.add_argument("src_id")
    p_cl.add_argument("dst_id")
    p_cl.add_argument("--tables", help="directory mode: comma-separated table file names to limit to")
    p_cl.add_argument("--replace-in", metavar="COLUMNS",
                      help="comma-separated columns in which src_id text is replaced by dst_id")
    p_cl.add_argument("--dry-run", action="store_true", help="print the diff, do not write")
    p_cl.set_defaults(func=cmd_clone)
