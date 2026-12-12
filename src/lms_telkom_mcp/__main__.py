from argparse import ArgumentParser

from .server import mcp


def main() -> None:
    parser = ArgumentParser(prog="lms-telkom-mcp")
    parser.add_argument("--http", action="store_true", help="serve on 127.0.0.1 instead of stdio")
    parser.add_argument("--port", type=int, default=8768, help="port for --http (default: 8768)")
    args = parser.parse_args()
    # HTTP has no login of its own, so the host is deliberately not configurable.
    mcp.settings.port = args.port
    mcp.run(transport="streamable-http" if args.http else "stdio")


if __name__ == "__main__":
    main()
