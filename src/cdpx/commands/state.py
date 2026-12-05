"""Session state, network, console, and capture CLI command family."""

from __future__ import annotations

import argparse

from cdpx import scenarios
from cdpx.commands.artifacts import cmd_pdf, cmd_screenshot
from cdpx.commands.shared import (
    assert_session_current as _assert_session_current,
)
from cdpx.commands.shared import (
    browser_client as _client,
)
from cdpx.commands.shared import (
    emit_json as _out,
)
from cdpx.commands.shared import (
    emit_ndjson as _ndjson,
)
from cdpx.commands.shared import (
    resolve_sensitive_value as _resolve_sensitive_value,
)
from cdpx.primitives import capture, net, state


def cmd_console(args) -> None:
    with _client(args) as c:
        if args.options.follow:
            try:
                for entry in capture.console_follow(
                    c,
                    max_entries=args.options.max,
                    context=args.redaction,
                ):
                    _assert_session_current(args, c)
                    _ndjson(args, entry)
                _assert_session_current(args, c)
            except KeyboardInterrupt:
                return
        else:
            result = capture.console_capture(
                c,
                duration=args.options.duration,
                context=args.redaction,
            )
            _assert_session_current(args, c)
            _out(
                args,
                result,
            )


def cmd_network(args) -> None:
    with _client(args) as c:
        result = net.capture(
            c,
            args.options.url,
            timeout=args.options.timeout,
            settle=args.options.settle,
            context=args.redaction,
        )
        _assert_session_current(args, c)
        _out(args, result)


def cmd_cookies(args) -> None:
    if args.options.action == "set":
        value = _resolve_sensitive_value(
            args,
            literal=None,
            env_name=args.options.value_env,
            label="cookies set",
        )
        missing = [
            flag
            for flag, item in (("--name", args.options.name), ("--url", args.options.url))
            if item is None
        ]
        if missing:
            raise scenarios.ScenarioUsageError(f"cookies set: {', '.join(missing)} required")
        if args.options.show_values:
            raise scenarios.ScenarioUsageError("cookies set: --show-values not supported")
    elif any(
        value is not None for value in (args.options.name, args.options.value_env, args.options.url)
    ):
        raise scenarios.ScenarioUsageError(
            f"cookies {args.options.action}: --name/--value/--url not supported"
        )
    elif args.options.action == "clear" and args.options.show_values:
        raise scenarios.ScenarioUsageError("cookies clear: --show-values not supported")
    with _client(args) as c:
        if args.options.action == "get":
            _out(args, state.get_cookies(c, show_values=args.options.show_values))
        elif args.options.action == "set":
            _out(args, state.set_cookie(c, args.options.name, value, args.options.url))
        elif args.options.action == "clear":
            _out(args, state.clear_cookies(c))


def cmd_storage(args) -> None:
    with _client(args) as c:
        result = state.get_storage(c, kind=args.options.kind, show_values=args.options.show_values)
        _assert_session_current(args, c)
        _out(args, result)


def _clip_argument(value: str) -> tuple[float, float, float, float]:
    try:
        return capture.parse_clip(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _padding_argument(value: str) -> float:
    try:
        return capture.validate_padding(float(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def register_commands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    parser = sub.add_parser("screenshot", help="PNG or JPEG screenshot")
    parser.add_argument("-o", "--output", default="screenshot.png")
    region = parser.add_mutually_exclusive_group()
    region.add_argument("--full-page", action="store_true")
    region.add_argument(
        "--selector",
        default=None,
        help="crop the capture to the first element matching this CSS selector",
    )
    region.add_argument(
        "--clip",
        type=_clip_argument,
        default=None,
        metavar="X,Y,W,H",
        help="crop to a region in CSS pixels, document coordinates",
    )
    parser.add_argument(
        "--padding",
        type=_padding_argument,
        default=0.0,
        metavar="PX",
        help="extra CSS pixels around --selector (0-512)",
    )
    parser.add_argument("--format", dest="fmt", choices=["png", "jpeg"], default="png")
    parser.set_defaults(func=cmd_screenshot)

    parser = sub.add_parser("pdf", help="print the page as PDF")
    parser.add_argument("-o", "--output", default="page.pdf")
    parser.set_defaults(func=cmd_pdf)

    parser = sub.add_parser("console", help="capture JS logs and exceptions")
    parser.add_argument("--duration", type=float, default=2.0)
    parser.add_argument("--follow", action="store_true", help="stream NDJSON until Ctrl-C or --max")
    parser.add_argument(
        "--max", type=int, default=None, help="max number of entries in follow mode"
    )
    parser.set_defaults(func=cmd_console)

    parser = sub.add_parser("network", help="navigate while capturing network activity")
    parser.add_argument("url")
    parser.add_argument("--settle", type=float, default=0.5)
    parser.set_defaults(func=cmd_network)

    parser = sub.add_parser("cookies", help="cookies (values redacted by default)")
    parser.add_argument("action", choices=["get", "set", "clear"])
    parser.add_argument("--show-values", action="store_true")
    parser.add_argument("--name", default=None)
    parser.add_argument("--value-env", default=None, help="read the value from this variable")
    parser.add_argument("--url", default=None)
    parser.set_defaults(func=cmd_cookies)

    parser = sub.add_parser("storage", help="localStorage / sessionStorage")
    parser.add_argument("--kind", choices=["local", "session"], default="local")
    parser.add_argument("--show-values", action="store_true")
    parser.set_defaults(func=cmd_storage)
