"""Run the score keeper: ``python -m app``."""

import uvicorn

from app.config import host, port

# Live-score streams stay open until the page leaves. On a stop signal uvicorn
# waits this long for open requests, then cancels the streams. Without it a
# deploy waits out the whole pod shutdown period for nothing.
GRACEFUL_SHUTDOWN_SECONDS = 5


def main() -> None:
    uvicorn.run(
        "app.main:app",
        host=host(),
        port=port(),
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )


if __name__ == "__main__":
    main()
