import argparse
from pathlib import Path

import uvicorn

from .protocol import Config
from .server import build_app


def main():
    parser = argparse.ArgumentParser(description="Run MeowAI DevTeam on loopback.")
    parser.add_argument("--port", type=int, default=8765, choices=range(1024, 65536), metavar="1024–65535")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path(".meowteam"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--archive", action="store_true", help="Serve old simulated tasks read-only.")
    modes.add_argument("--allow-mock-for-test", action="store_true", help="Explicit local test runs only.")
    arguments = parser.parse_args()
    config = Config.model_validate_json(arguments.config.read_bytes()) if arguments.config else Config()
    if arguments.archive and (config.mode != "mock" or not arguments.data_dir.joinpath("meowteam.sqlite3").is_file()):
        parser.error("--archive requires an existing simulated database")
    if config.mode == "mock" and not (arguments.archive or arguments.allow_mock_for_test):
        parser.error("Mock dispatch is disabled by default. Open Start-MeowAI.cmd or use --archive.")
    local = arguments.data_dir.resolve()
    print(f"MeowAI DevTeam ({config.mode})  http://127.0.0.1:{arguments.port}/")
    print(f"Local role token file: {local / 'roles.local.json'}")
    uvicorn.run(build_app(local, config, port=arguments.port, archive=arguments.archive),
                host="127.0.0.1", port=arguments.port, access_log=False)


if __name__ == "__main__":
    main()
