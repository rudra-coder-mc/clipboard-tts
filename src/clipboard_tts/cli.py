"""Argument-parsed CLI entrypoint for Clipboard TTS daemon and IPC controls."""

import argparse
import base64
import json
import sys

from clipboard_tts.clipboard import get_clipboard_text
from clipboard_tts.config import get_socket_path, load_config
from clipboard_tts.ipc import send_socket_command
from clipboard_tts.sanitizer import DEFAULT_LOG_MAX_MB, SanitizeLogger


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clipboard-tts",
        description="Clipboard Text-to-Speech (TTS) daemon and CLI controller.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--daemon", action="store_true", help="Run background daemon minimized to tray.")
    group.add_argument("--speak", action="store_true", help="Read current clipboard text aloud.")
    group.add_argument("--stop", action="store_true", help="Stop active playback.")
    group.add_argument("--pause", action="store_true", help="Pause or resume playback.")
    group.add_argument("--next", action="store_true", help="Skip to next sentence.")
    group.add_argument("--prev", action="store_true", help="Skip to previous sentence.")
    group.add_argument("--reload", action="store_true", help="Reload config.json in the running daemon.")
    group.add_argument("--speed", metavar="SPEC", help="Set speed (e.g. +10, -10, +0.1x, 1.5x, 25).")
    group.add_argument("--status", action="store_true", help="Print daemon playback status JSON.")
    group.add_argument("--toggle", action="store_true", help="Toggle playback (speak clipboard or stop).")
    group.add_argument("--show", action="store_true", help="Show the Voice Reader dashboard window.")
    group.add_argument("--last-log", "--inspect-last", dest="last_log", action="store_true", help="Show last sanitize log entry.")
    group.add_argument("--log-stats", action="store_true", help="Show sanitize log disk usage stats.")
    group.add_argument("--clear-logs", action="store_true", help="Clear sanitize audit logs.")
    parser.add_argument("--json", action="store_true", help="Format --last-log output as JSON.")
    return parser


def _require_daemon_cmd(cmd: str) -> None:
    if send_socket_command(get_socket_path(), cmd):
        sys.exit(0)
    print("Clipboard TTS daemon is not running.", file=sys.stderr, flush=True)
    sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    sock = get_socket_path()

    if args.stop:
        _require_daemon_cmd("STOP")
    if args.pause:
        _require_daemon_cmd("PAUSE")
    if args.next:
        _require_daemon_cmd("NEXT")
    if args.prev:
        _require_daemon_cmd("PREV")
    if args.reload:
        _require_daemon_cmd("RELOAD")
    if args.speed is not None:
        _require_daemon_cmd(f"SPEED {args.speed}")
    if args.toggle:
        _require_daemon_cmd("TOGGLE")
    if args.show:
        _require_daemon_cmd("SHOW")
    if args.speak:
        text = get_clipboard_text()
        if text:
            b64 = base64.b64encode(text.encode("utf-8")).decode("utf-8")
            _require_daemon_cmd(f"SPEAK_B64 {b64}")
        _require_daemon_cmd("SPEAK")
    if args.status:
        resp = send_socket_command(sock, "STATUS", return_response=True)
        if resp is not None:
            print(resp, flush=True)
            sys.exit(0)
        print("Clipboard TTS daemon is not running.", file=sys.stderr, flush=True)
        sys.exit(1)
    if args.last_log:
        logger = SanitizeLogger(max_mb=load_config().get("log_max_mb", DEFAULT_LOG_MAX_MB))
        entry = logger.get_last()
        if not entry:
            print("No sanitize logs recorded yet.", flush=True)
            sys.exit(0)
        if args.json:
            print(json.dumps(entry, indent=2, ensure_ascii=False), flush=True)
        else:
            stats = logger.get_stats()
            print(f"Timestamp : {entry.get('timestamp', '')}")
            print(f"Source    : {entry.get('source', '')} (cleaner={'ON' if entry.get('cleaner_enabled') else 'OFF'})")
            print(f"Sentences : {entry.get('sentences_count', 0)} | chars: {entry.get('raw_chars', 0)} -> {entry.get('clean_chars', 0)}")
            print(f"Log Usage : {stats['total_mb']:.3f} MB / {stats['max_mb']:.1f} MB ({stats['usage_pct']:.2f}%) [{stats['file_count']} file(s)]")
            print(f"Rules     : {json.dumps(entry.get('rules_applied', {}))}")
            flagged = entry.get("flagged_artifacts") or []
            print(f"Flagged   : {len(flagged)}" + (f" -> {flagged}" if flagged else " (clean)"))
            print("\n--- CLEANED (SPOKEN) ---\n" + entry.get("clean_text", ""))
            print("\n--- ORIGINAL (RAW) ---\n" + entry.get("raw_text", ""))
        sys.exit(0)
    if args.log_stats:
        logger = SanitizeLogger(max_mb=load_config().get("log_max_mb", DEFAULT_LOG_MAX_MB))
        print(json.dumps(logger.get_stats(), indent=2), flush=True)
        sys.exit(0)
    if args.clear_logs:
        logger = SanitizeLogger(max_mb=load_config().get("log_max_mb", DEFAULT_LOG_MAX_MB))
        removed = logger.clear()
        send_socket_command(sock, "CLEAR_LOGS")
        print(f"Cleared {removed} log file(s).", flush=True)
        sys.exit(0)

    # Start daemon (or focus existing window if already running without --daemon)
    if send_socket_command(sock, "PING"):
        if args.daemon:
            print("Clipboard TTS daemon is already running.", flush=True)
            sys.exit(0)
        send_socket_command(sock, "SHOW")
        sys.exit(0)

    from clipboard_tts.daemon import run_daemon

    run_daemon(start_minimized=args.daemon)
