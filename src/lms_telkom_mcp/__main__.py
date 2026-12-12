import os
from argparse import ArgumentParser

from .server import mcp


def main() -> None:
    parser = ArgumentParser(prog="lms-telkom-mcp")
    parser.add_argument("--http", action="store_true", help="serve on 127.0.0.1 instead of stdio")
    parser.add_argument("--port", type=int, default=8768, help="port for --http (default: 8768)")
    parser.add_argument(
        "--files-port", type=int, default=8769, help="file transfer port (default: 8769)"
    )
    args = parser.parse_args()
    # Gateways keep reusing a session ID after a restart, so do not depend on one.
    mcp.settings.stateless_http = True
    public_url = os.getenv("LMS_PUBLIC_URL")
    if args.http and public_url is not None:
        from .transfers import Transfers, serve_http

        try:
            transfers = Transfers(public_url)
            serve_http(mcp, transfers, args.port, args.files_port)
        except (ValueError, OSError, OverflowError) as exc:
            parser.error(str(exc))
        return

    # HTTP has no login of its own, so the host is deliberately not configurable.
    mcp.settings.port = args.port
    mcp.run(transport="streamable-http" if args.http else "stdio")


if __name__ == "__main__":
    main()
