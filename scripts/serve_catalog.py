"""For debugging, serve generated STAC documents to a local browser with CORS enabled."""

import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Sequence

DEFAULT_CATALOG_DIRECTORY = Path("tests/data/out_actual/build")
DEFAULT_SERVE_PORT = 8000


class CORSRequestHandler(SimpleHTTPRequestHandler):
    """Allow browser apps on another local port to fetch served catalog files."""

    def end_headers(self) -> None:
        """Add the CORS header before sending response headers."""
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()


def main(argv: Sequence[str] | None = None) -> int:
    """Serve a local output directory on loopback for browser inspection."""
    parser = argparse.ArgumentParser(description="Serve local STAC output with CORS")
    parser.add_argument("--directory", type=Path, default=DEFAULT_CATALOG_DIRECTORY)
    parser.add_argument("--port", type=int, default=DEFAULT_SERVE_PORT)
    arguments = parser.parse_args(argv)
    directory = arguments.directory.expanduser().resolve(strict=True)
    handler = partial(CORSRequestHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", arguments.port), handler)
    print(f"Serving {directory} at http://localhost:{arguments.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
