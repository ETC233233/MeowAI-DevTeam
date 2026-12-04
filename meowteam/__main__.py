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
    arguments = parser.parse_args()
    config = Config.model_validate_json(arguments.config.read_bytes()) if arguments.config else Config()
    local = arguments.data_dir.resolve()
    print(f"MeowAI DevTeam ({config.mode})  http://127.0.0.1:{arguments.port}/")
    print(f"Local role token file: {local / 'roles.local.json'}")
    uvicorn.run(build_app(local, config, port=arguments.port),
                host="127.0.0.1", port=arguments.port, access_log=False)


if __name__ == "__main__":
    main()
