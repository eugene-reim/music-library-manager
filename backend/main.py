from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.api.v1 import router as v1_router
from backend.config import Settings
from backend.db import create_engine_from_settings, create_session_factory
from backend.errors import register_problem_handlers


def _mount_frontend(app: FastAPI, settings: Settings) -> None:
    dist_dir = settings.frontend_dist_path.expanduser().resolve()
    index_file = dist_dir / "index.html"
    if not index_file.is_file():
        return

    app_dir = dist_dir / "_app"
    if app_dir.is_dir():
        app.mount("/_app", StaticFiles(directory=app_dir), name="frontend-app")

    api_roots = {"api", settings.api_prefix.strip("/").split("/", 1)[0] or "api"}

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str):
        normalized = full_path.strip("/")
        first_segment = normalized.split("/", 1)[0] if normalized else ""
        if first_segment in api_roots:
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path:
            candidate = (dist_dir / full_path).resolve()
            if dist_dir != candidate and dist_dir not in candidate.parents:
                raise HTTPException(status_code=404, detail="Not Found")
            if candidate.is_file():
                return FileResponse(candidate)
        return FileResponse(index_file)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = create_engine_from_settings(settings)
    session_factory = create_session_factory(engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            app.state.engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        debug=settings.debug,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    register_problem_handlers(app)
    app.include_router(v1_router, prefix=settings.api_prefix)
    _mount_frontend(app, settings)
    return app
