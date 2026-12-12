import argparse
from pathlib import Path

import uvicorn

from app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the tool-call approval gateway")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--executor-url", required=True)
    args = parser.parse_args()
    app = create_app(args.data_dir, args.executor_url)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
