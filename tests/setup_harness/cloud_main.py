"""The real cloud server on a loopback port, for one scenario."""
import sys
from datetime import datetime, timezone
from unittest.mock import patch

from werkzeug.serving import make_server


def main(dsn: str, port: int) -> None:
    from cloud import db
    db.init(dsn)
    import cloud.server as server
    app = server.create_app({"server": {"admin_key": "harness-admin-key"}})
    clear = {"times": [datetime.now(timezone.utc)], "cloud_cover": [5],
             "precip_type": ["none"]}
    with patch("cloud.conditions.fetch_astronomy_weather", return_value=clear), \
            patch("cloud.conditions.fetch_weather", return_value=None):
        make_server("127.0.0.1", port, app, threaded=True).serve_forever()


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]))
