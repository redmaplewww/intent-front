import argparse
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn

from .api import install
from .backends import AdapterRouter
from .config import SettingsStore, environment
from .llm import FrontModel
from .lrv_loop import IntentFrontService


def create_app(data_dir=None, token=None):
    env = environment()
    root = Path(data_dir or env.get("INTENT_FRONT_DATA_DIR") or "./data").resolve()
    token = token or env.get("INTENT_FRONT_TOKEN")
    store = SettingsStore(root)
    service = IntentFrontService(root, FrontModel(store), AdapterRouter(store, root))

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await service.close()

    app = FastAPI(title="意图协作", lifespan=lifespan)
    if not token:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"])
    app.state.service = service
    install(app, service, store, token)

    @app.get("/health")
    async def health():
        return {"ok": True}

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
    return app


def main():
    env = environment()
    parser = argparse.ArgumentParser(description="独立意图工作台")
    parser.add_argument("--host", default=env.get("INTENT_FRONT_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(env.get("INTENT_FRONT_PORT", "8765")))
    parser.add_argument("--data-dir", default=env.get("INTENT_FRONT_DATA_DIR", "./data"))
    parser.add_argument("--token", default=env.get("INTENT_FRONT_TOKEN"))
    args = parser.parse_args()
    if args.host not in ("localhost", "127.0.0.1", "::1") and not args.token:
        parser.error("对外监听请设置 INTENT_FRONT_TOKEN 或 --token")
    uvicorn.run(create_app(args.data_dir, args.token), host=args.host, port=args.port)
