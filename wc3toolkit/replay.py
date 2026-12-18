"""Decode Warcraft III replays (.w3g) and extract W3MMD messages.

Supported containers:

* Classic replays (patch 1.07 to 1.31): 8-byte block headers
  (u16 compressed size, u16 decompressed size, u32 checksum).
* Reforged replays (game version >= 10032): 12-byte block headers
  (u32 compressed size, u32 decompressed size, u32 checksum). Their zlib
  streams are not finalized (no Z_FINISH), so zlib.decompress() raises on
  every block; each block is decoded with a zlib.decompressobj() instead.

W3MMD is the map-side stats protocol used by ladder sites. A map emits
messages through the game cache ("MMD.Dat", mission keys "val:<n>"), which
show up in the replay as SyncStoredInteger actions.
"""

import json
import re
import struct
import zlib

REPLAY_MAGIC = b"Warcraft III recorded game\x1a\x00"


class ReplayError(Exception):
    pass


def read_header(data):
    if len(data) < 0x40 or data[:28] != REPLAY_MAGIC:
        raise ReplayError("not a Warcraft III .w3g replay")
    header_size, comp_size, header_version, decomp_size, blocks = struct.unpack_from("<IIIII", data, 28)
    info = {
        "header_size": header_size,
        "compressed_size": comp_size,
        "header_version": header_version,
        "decompressed_size": decomp_size,
        "blocks": blocks,
        "product": None,
        "game_version": None,
        "build": None,
        "multiplayer": None,
        "duration_ms": None,
    }
    if header_version == 1 and len(data) >= 0x44:
        product, version, build, flags, length = struct.unpack_from("<4sIHHI", data, 0x30)
        info.update(product=product[::-1].decode("latin-1"), game_version=version, build=build,
                    multiplayer=bool(flags & 0x8000), duration_ms=length)
    elif header_version == 0:
        _, version, build, flags, length = struct.unpack_from("<HHHHI", data, 0x30)
        info.update(product="WAR3", game_version=version, build=build,
                    multiplayer=bool(flags & 0x8000), duration_ms=length)
    return info


def _decode_blocks(data, pos, count, header_len):
    """Decode up to count blocks starting at pos. Returns (chunks, blocks_ok)."""
    chunks = []
    for _ in range(count):
        if pos + header_len > len(data):
            break
        if header_len == 12:
            comp_size = struct.unpack_from("<I", data, pos)[0]
        else:
            comp_size = struct.unpack_from("<H", data, pos)[0]
        if comp_size == 0 or pos + header_len + comp_size > len(data):
            break
        try:
            chunks.append(zlib.decompressobj().decompress(data[pos + header_len:pos + header_len + comp_size]))
        except zlib.error:
            break
        pos += header_len + comp_size
    return chunks, len(chunks)


def _scan_zlib(data, start):
    """Last resort: decode every zlib stream that can be found after start."""
    chunks = []
    i = start
    while i < len(data) - 2:
        if data[i] == 0x78 and data[i + 1] in (0x01, 0x5E, 0x9C, 0xDA):
            try:
                out = zlib.decompressobj().decompress(data[i:])
                if len(out) >= 16:
                    chunks.append(out)
                    i += 16
                    continue
            except zlib.error:
                pass
        i += 1
    return chunks


def decompress(data):
    """Return (stream_bytes, info). info includes the method and recovered block counts."""
    info = read_header(data)
    start, count, total = info["header_size"], info["blocks"], info["decompressed_size"]

    attempts = []
    if (info["game_version"] or 0) >= 10032:
        attempts.append(("reforged-12-byte-blocks", 12))
    attempts.append(("classic-8-byte-blocks", 8))

    best = None
    for method, header_len in attempts:
        chunks, ok = _decode_blocks(data, start, count, header_len)
        candidate = (b"".join(chunks), method, ok)
        if best is None or len(candidate[0]) > len(best[0]):
            best = candidate
        if count and ok == count:
            break
    stream, method, ok = best
    if not stream:
        stream, method, ok = b"".join(_scan_zlib(data, start)), "zlib-scan", 0

    # The last block is zero-padded to 8 KB; trim to the size from the header.
    if 0 < total <= len(stream):
        stream = stream[:total]
    info.update(method=method, blocks_decoded=ok, recovered_bytes=len(stream))
    return stream, info


def _cstr(buf, pos):
    end = buf.index(b"\x00", pos)
    return buf[pos:end], end + 1


def decode_stat_string(enc):
    """Decode the 'encoded string' holding map settings, map path and creator."""
    out = bytearray()
    mask = 0
    for i, b in enumerate(enc):
        if i % 8 == 0:
            mask = b
        else:
            out.append(b - 1 if not (mask & (1 << (i % 8))) else b)
    return bytes(out)


def game_info(stream):
    """Best-effort parse of host, game name, map path and player names."""
    info = {}
    try:
        pos = 4
        pos += 1  # record id (0x00 = host)
        info["host_id"] = stream[pos]
        pos += 1
        name, pos = _cstr(stream, pos)
        info["host"] = name.decode("utf-8", errors="replace")
        pos += 1 + stream[pos]  # additional data
        game_name, pos = _cstr(stream, pos)
        info["game_name"] = game_name.decode("utf-8", errors="replace")
        pos += 1  # null byte
        enc, pos = _cstr(stream, pos)
        settings = decode_stat_string(enc)
        map_path, rest = _cstr(settings, 13)
        creator, _ = _cstr(settings, rest)
        info["map_path"] = map_path.decode("utf-8", errors="replace")
        info["map_creator"] = creator.decode("utf-8", errors="replace")
        info["player_slots"], _, _ = struct.unpack_from("<III", stream, pos)
        pos += 12
        players = [info["host"]]
        while pos < len(stream) and stream[pos] == 0x16:
            pname, pos = _cstr(stream, pos + 2)
            players.append(pname.decode("utf-8", errors="replace"))
            pos += 1 + stream[pos] + 4
        info["players"] = players
    except (IndexError, ValueError, struct.error):
        info["parse_note"] = "game info only partially decoded"
    return info


# --- W3MMD --------------------------------------------------------------------

# SyncStoredInteger embeds null-terminated strings: "MMD.Dat\0val:<n>\0<message>\0"
_VAL_RE = re.compile(rb"val:(\d+)\x00([^\x00]{1,4096})\x00")


def split_w3mmd_args(line):
    """Split a W3MMD message on unescaped spaces and remove backslash escapes."""
    tokens, buf, i = [], [], 0
    have = False
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line):
            buf.append(line[i + 1])
            have = True
            i += 2
        elif ch == " ":
            if have:
                tokens.append("".join(buf))
            buf, have = [], False
            i += 1
        else:
            buf.append(ch)
            have = True
            i += 1
    if have:
        tokens.append("".join(buf))
    return tokens


def extract_w3mmd(stream):
    """Return W3MMD messages [{seq, raw, args}] sorted by sequence number (deduplicated)."""
    seen = set()
    messages = []
    for seq_b, payload_b in _VAL_RE.findall(stream):
        seq = int(seq_b)
        if seq in seen:
            continue
        seen.add(seq)
        raw = payload_b.decode("utf-8", errors="replace")
        messages.append({"seq": seq, "raw": raw, "args": split_w3mmd_args(raw)})
    messages.sort(key=lambda m: m["seq"])
    return messages


def _number(value):
    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return None


def summarize_w3mmd(messages):
    """Build players, flags, final variable values and event rows from messages."""
    players, flags, var_defs, values, event_defs, events = {}, {}, {}, {}, {}, []
    for msg in messages:
        a = msg["args"]
        if not a:
            continue
        kind = a[0]
        if kind == "init" and len(a) >= 4 and a[1] == "pid":
            players[a[2]] = " ".join(a[3:])
        elif kind == "FlagP" and len(a) >= 3:
            flags.setdefault(a[1], []).append(a[2])
        elif kind == "DefVarP" and len(a) >= 3:
            var_defs[a[1]] = a[2]
        elif kind == "VarP" and len(a) >= 5:
            pid, name, op, value = a[1], a[2], a[3], " ".join(a[4:])
            key = (pid, name)
            if op == "=":
                values[key] = value
            elif op in ("+=", "-="):
                cur = _number(str(values.get(key, 0))) or 0
                delta = _number(value) or 0
                values[key] = cur + delta if op == "+=" else cur - delta
        elif kind == "DefEvent" and len(a) >= 3:
            try:
                argc = int(a[2])
            except ValueError:
                argc = 0
            event_defs[a[1]] = {"args": a[3:3 + argc], "format": " ".join(a[3 + argc:])}
        elif kind == "Event" and len(a) >= 2:
            names = event_defs.get(a[1], {}).get("args", [])
            vals = a[2:]
            row = {"seq": msg["seq"], "event": a[1]}
            for i, val in enumerate(vals):
                row[names[i] if i < len(names) else "arg%d" % (i + 1)] = val
            events.append(row)
    variables = [{"pid": pid, "name": name, "type": var_defs.get(name), "value": val}
                 for (pid, name), val in sorted(values.items(), key=lambda kv: (_number(kv[0][0]) or 0, kv[0][1]))]
    return {"players": players, "flags": flags, "variables": variables,
            "event_defs": event_defs, "events": events}


def print_table(rows, columns):
    widths = [max([len(str(c))] + [len(str(r.get(c, ""))) for r in rows]) for c in columns]
    print("  " + "  ".join(str(c).ljust(w) for c, w in zip(columns, widths)))
    for r in rows:
        print("  " + "  ".join(str(r.get(c, "")).ljust(w) for c, w in zip(columns, widths)))


# --- CLI commands -------------------------------------------------------------


def _load(path):
    with open(path, "rb") as f:
        return decompress(f.read())


def cmd_dump(args):
    stream, info = _load(args.replay)
    meta = game_info(stream)
    if args.out:
        with open(args.out, "wb") as f:
            f.write(stream)
    if args.json:
        print(json.dumps({"header": info, "game": meta}, indent=2))
        return 0
    dur = info["duration_ms"]
    print("REPLAY: %s" % args.replay)
    print("  product %s, game version %s, build %s, %s" % (
        info["product"], info["game_version"], info["build"],
        "multiplayer" if info["multiplayer"] else "single player / local"))
    if dur is not None:
        print("  duration %d:%02d (%d ms)" % (dur // 60000, (dur // 1000) % 60, dur))
    print("  blocks decoded %d / %d (%s)" % (info["blocks_decoded"], info["blocks"], info["method"]))
    print("  recovered %s / %s decompressed bytes" % (
        format(info["recovered_bytes"], ","), format(info["decompressed_size"], ",")))
    for key in ("host", "game_name", "map_path", "map_creator", "players", "parse_note"):
        if key in meta:
            value = ", ".join(meta[key]) if isinstance(meta[key], list) else meta[key]
            print("  %s: %s" % (key.replace("_", " "), value))
    if args.out:
        print("  wrote decompressed stream to %s" % args.out)
    return 0 if info["recovered_bytes"] >= info["decompressed_size"] else 1


def cmd_w3mmd(args):
    stream, _ = _load(args.replay)
    messages = extract_w3mmd(stream)
    summary = summarize_w3mmd(messages)  # always from all messages, so DefEvent names apply
    if args.type:
        messages = [m for m in messages if m["args"] and m["args"][0] == args.type]
    if args.event:
        summary["events"] = [e for e in summary["events"] if e["event"] == args.event]

    if args.json:
        print(json.dumps({"messages": messages, "summary": summary}, indent=2))
        return 0
    if args.raw:
        for m in messages:
            print("%6d  %s" % (m["seq"], m["raw"]))
        print("%d W3MMD message(s)" % len(messages))
        return 0

    print("W3MMD: %d message(s) in %s" % (len(messages), args.replay))
    if summary["players"]:
        print("players: " + ", ".join("%s=%s" % kv for kv in sorted(summary["players"].items())))
    for pid, fl in sorted(summary["flags"].items()):
        print("flags %s (%s): %s" % (pid, summary["players"].get(pid, "?"), ", ".join(fl)))
    if summary["variables"]:
        print("variables (final values):")
        print_table(summary["variables"], ["pid", "name", "type", "value"])
    by_event = {}
    for row in summary["events"]:
        by_event.setdefault(row["event"], []).append(row)
    for name, rows in sorted(by_event.items()):
        columns = ["seq"]
        for r in rows:
            columns += [k for k in r if k not in ("seq", "event") and k not in columns]
        shown = rows if args.limit is None else rows[:args.limit]
        print("event %s: %d row(s)%s" % (name, len(rows), "" if len(shown) == len(rows) else
                                          " (showing %d)" % len(shown)))
        print_table(shown, columns)
    return 0


def register(subparsers):
    p = subparsers.add_parser("replay", help="decode .w3g replays and W3MMD messages")
    sub = p.add_subparsers(dest="replay_cmd", metavar="COMMAND")
    sub.required = True

    p_d = sub.add_parser("dump", help="header, block recovery and game info")
    p_d.add_argument("replay")
    p_d.add_argument("--out", help="write the decompressed replay stream to this file")
    p_d.add_argument("--json", action="store_true")
    p_d.set_defaults(func=cmd_dump)

    p_w = sub.add_parser("w3mmd", help="W3MMD players, flags, variables and event tables")
    p_w.add_argument("replay")
    p_w.add_argument("--type", help="only messages of this type (init, DefVarP, VarP, FlagP, DefEvent, Event, ...)")
    p_w.add_argument("--event", help="only events with this name")
    p_w.add_argument("--raw", action="store_true", help="print every message as sent")
    p_w.add_argument("--limit", type=int, help="max rows per event table")
    p_w.add_argument("--json", action="store_true")
    p_w.set_defaults(func=cmd_w3mmd)
