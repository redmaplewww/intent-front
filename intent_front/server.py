import argparse
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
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
    router = AdapterRouter(store, root)
    service = IntentFrontService(root, FrontModel(store), router, store=store)

    @asynccontextmanager
    async def lifespan(app):
        app.state.loop = asyncio.get_running_loop()
        app.state.hosts.start()
        watcher = asyncio.create_task(app.state.hosts.watch())
        try:
            yield
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            app.state.hosts.loop = None
            await service.close()

    app = FastAPI(title="意图协作", lifespan=lifespan)
    if not token:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"])
    app.state.service = service
    install(app, service, store, token)
    router.registry = app.state.hosts

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(Path(__file__).parent / "static" / "index.html", headers={
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; connect-src 'self'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-src 'self' about:; "
            "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        })

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
    return app


def main(desktop=False):
    env = environment()
    parser = argparse.ArgumentParser(description="独立意图工作台")
    parser.add_argument("--host", default=env.get("INTENT_FRONT_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--data-dir", default=env.get("INTENT_FRONT_DATA_DIR", "./data"))
    parser.add_argument("--token", default=env.get("INTENT_FRONT_TOKEN"))
    parser.add_argument("--desktop", action="store_true", default=desktop)
    args = parser.parse_args()
    if args.desktop:
        from .desktop import launch
        return launch(create_app(args.data_dir, args.token), args.port if args.port is not None else int(env.get("INTENT_FRONT_PORT") or 0))
    if args.port is None:
        args.port = int(env.get("INTENT_FRONT_PORT") or 8765)
    if args.host not in ("localhost", "127.0.0.1", "::1") and not args.token:
        parser.error("对外监听请设置 INTENT_FRONT_TOKEN 或 --token")
    uvicorn.run(create_app(args.data_dir, args.token), host=args.host, port=args.port)
