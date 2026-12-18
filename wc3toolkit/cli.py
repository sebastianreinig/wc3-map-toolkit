"""Command line entry point: python3 -m wc3toolkit <command> ..."""

import argparse
import sys

from . import __version__, checks, jass_index, jass_modules, mpq, replay, slk

KNOWN_ERRORS = (slk.SlkError, mpq.MpqError, replay.ReplayError, jass_modules.ModuleError, OSError, ValueError)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="wc3toolkit",
        description="Tools for Warcraft III map authors: SLK tables, MPQ archives, replays, JASS scripts.")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True
    slk.register(sub)
    mpq.register(sub)
    replay.register(sub)
    jass_index.register(sub)
    jass_modules.register(sub)
    checks.register(sub)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except KNOWN_ERRORS as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
