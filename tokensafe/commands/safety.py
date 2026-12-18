"""CLI handlers for the P4 safety commands: screen, canary, test-integrity."""

import json
import os
import sys
from typing import Any, List


def _split_flags(argv: List[str], value_flags: tuple) -> tuple:
    """Split argv into positional words and `--flag value` pairs."""
    flags = {}
    words: List[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in value_flags and index + 1 < len(argv):
            flags[arg] = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--") and arg not in ("--json",):
            flags[arg] = True
            index += 1
            continue
        words.append(arg)
        index += 1
    return words, flags


def handle_screen(command: str, args: List[str], cli: Any) -> None:
    """`tokensafe screen "<text>" | --file PATH [--origin web] [--json]`."""
    from tokensafe import content_screen

    argv = list(args[1:] if args and args[0] == command else args)
    words, flags = _split_flags(argv, ("--origin", "--file"))
    as_json = "--json" in argv

    if flags.get("--file"):
        try:
            with open(str(flags["--file"]), "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            print(f"\033[31mError: cannot read {flags['--file']}: {exc}\033[0m")
            sys.exit(1)
        origin = str(flags.get("--origin") or flags["--file"])
    else:
        text = " ".join(words).strip()
        origin = str(flags.get("--origin") or "cli")

    if not text:
        print('Usage: tokensafe screen "<text>" [--origin web] [--json]')
        print("       tokensafe screen --file <path> [--origin file]")
        sys.exit(2)

    report = content_screen.screen(text, origin=origin)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(content_screen.render(report))
        if report["verdict"] != "clean":
            print()
            print(content_screen.quarantine(text, report))
    sys.exit(1 if report["verdict"] == "quarantined" else 0)


def handle_canary(command: str, args: List[str], cli: Any) -> None:
    """`tokensafe canary list|mint|scan|revoke|rotate ...`."""
    from tokensafe import canary

    argv = list(args[1:] if args and args[0] == command else args)
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    sub = argv[0] if argv else "list"

    if sub in ("list", "ls"):
        if as_json:
            print(json.dumps(canary.tokens(include_revoked="--all" in argv), ensure_ascii=False, indent=2))
        else:
            print(canary.render_list(include_revoked="--all" in argv))
        return

    if sub in ("mint", "new", "create"):
        label = argv[1] if len(argv) > 1 else "general"
        place = ""
        if "--place" in argv:
            index = argv.index("--place")
            place = argv[index + 1] if index + 1 < len(argv) else ""
        entry = canary.mint(label, place=place)
        if as_json:
            print(json.dumps(entry, ensure_ascii=False, indent=2))
        else:
            print(f"canary {entry['token']} label={entry['label']}")
            print("  plant it where a secret would plausibly live; touching it is the signal.")
        return

    if sub in ("scan", "check"):
        text = " ".join(argv[1:]).strip()
        if not text:
            print('Usage: tokensafe canary scan "<text>"')
            sys.exit(2)
        found = canary.scan(text)
        if as_json:
            print(json.dumps({"tokens": found}, ensure_ascii=False, indent=2))
        elif found:
            print(canary.refusal(found[0], "cli scan"))
        else:
            print("no canary tokens found")
        sys.exit(1 if found else 0)

    if sub in ("revoke", "retire"):
        if len(argv) < 2:
            print("Usage: tokensafe canary revoke <token>")
            sys.exit(2)
        ok = canary.revoke(argv[1])
        print("revoked" if ok else "not found or already revoked")
        sys.exit(0 if ok else 1)

    if sub == "rotate":
        label = argv[1] if len(argv) > 1 else "general"
        entry = canary.rotate(label)
        if as_json:
            print(json.dumps(entry, ensure_ascii=False, indent=2))
        else:
            print(f"rotated {label}: {entry['token']}")
        return

    print("Usage: tokensafe canary <list|mint|scan|revoke|rotate> ...")
    sys.exit(2)


def handle_test_integrity(command: str, args: List[str], cli: Any) -> None:
    """`tokensafe test-integrity [--diff FILE|-] [paths...] [--json]`."""
    from tokensafe import test_integrity

    argv = list(args[1:] if args and args[0] == command else args)
    words, flags = _split_flags(argv, ("--diff",))
    as_json = "--json" in argv

    advisories: List[dict] = []
    if flags.get("--diff"):
        source = str(flags["--diff"])
        try:
            if source == "-":
                diff_text = sys.stdin.read()
            else:
                with open(source, "r", encoding="utf-8", errors="replace") as fh:
                    diff_text = fh.read()
        except OSError as exc:
            print(f"\033[31mError: cannot read {source}: {exc}\033[0m")
            sys.exit(1)
        advisories = test_integrity.audit_diff(diff_text)
    elif words:
        advisories = test_integrity.audit_paths(words, root=os.getcwd())
    else:
        print("Usage: tokensafe test-integrity --diff <file|-> | <test paths...> [--json]")
        sys.exit(2)

    if as_json:
        print(json.dumps({"advisories": advisories, "blocking": test_integrity.has_blocking(advisories)},
                         ensure_ascii=False, indent=2))
    else:
        print(test_integrity.render(advisories))
    sys.exit(1 if test_integrity.has_blocking(advisories) else 0)
