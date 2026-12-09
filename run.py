import asyncio
import logging
import sys
import uuid
from contextvars import ContextVar

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import FileResponse

from app.routes.catalog import catalog_router
from app.routes.manifest import manifest_router
from app.routes.meta import meta_router
from app.routes.stream import stream_router
from app.routes.translate import translate_router
from app.utils.anime_mapping import load_mapping
from config import Config
from version import __version__

# Per-request ID via contextvars
request_id_var: ContextVar[str] = ContextVar('request_id', default='-')


class RequestIdFilter(logging.Filter):
    """Inject request_id into every log record."""
    def filter(self, record):
        record.request_id = request_id_var.get('-')
        return True


# Configure logging at module level
logging.basicConfig(
    format='%(asctime)s %(levelname)s [%(request_id)s] %(message)s',
    level=logging.INFO,
    stream=sys.stdout,
    force=True
)
# Add filter to root logger so all loggers inherit it
for handler in logging.root.handlers:
    handler.addFilter(RequestIdFilter())

templates = Jinja2Templates(directory="templates")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    load_mapping()
    # Ensure tables exist (Turso migration)
    from app.db import execute
    await execute("""
        CREATE TABLE IF NOT EXISTS season_episodes_cache (
            cache_key TEXT PRIMARY KEY,
            episodes TEXT,
            timestamp INTEGER
        )
    """)
    await execute("""
        CREATE TABLE IF NOT EXISTS translation_queue (
            mal_id TEXT NOT NULL,
            queue_type TEXT NOT NULL DEFAULT 'both',
            tvdb_id INTEGER,
            created_at INTEGER,
            PRIMARY KEY (mal_id, queue_type)
        )
    """)
    # Migrate translation_queue from single PK (mal_id) to composite PK (mal_id, queue_type)
    # Old schema prevented having both 'meta' and 'videos' entries for the same anime
    try:
        existing = await execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='translation_queue'")
        if existing and 'PRIMARY KEY (mal_id, queue_type)' not in (existing[0].get('sql') or existing[0][0] or ''):
            logging.info("[Startup] Migrating translation_queue to composite primary key...")
            await execute("ALTER TABLE translation_queue RENAME TO translation_queue_old")
            await execute("""
                CREATE TABLE translation_queue (
                    mal_id TEXT NOT NULL,
                    queue_type TEXT NOT NULL DEFAULT 'both',
                    tvdb_id INTEGER,
                    created_at INTEGER,
                    PRIMARY KEY (mal_id, queue_type)
                )
            """)
            await execute(
                "INSERT OR IGNORE INTO translation_queue (mal_id, queue_type, tvdb_id, created_at) "
                "SELECT mal_id, queue_type, tvdb_id, created_at FROM translation_queue_old"
            )
            await execute("DROP TABLE translation_queue_old")
            # Re-populate queue — old PK caused entries to be silently dropped
            await execute(
                r"INSERT OR IGNORE INTO translation_queue (mal_id, queue_type, created_at) "
                r"SELECT mal_id, 'meta', timestamp FROM meta_cache WHERE meta LIKE '%_untranslated_description%'"
            )
            await execute(
                r"INSERT OR IGNORE INTO translation_queue (mal_id, queue_type, created_at) "
                r"SELECT mal_id, 'videos', timestamp FROM videos_cache WHERE videos LIKE '%_untranslated_%'"
            )
            count_after = await execute("SELECT COUNT(*) as cnt FROM translation_queue WHERE mal_id != '__migrated__'")
            logging.info(f"[Startup] Migration done, queue now has {count_after[0]['cnt']} entries")
    except Exception as e:
        logging.warning(f"[Startup] translation_queue migration check: {e}")
    # Populate translation_queue from existing data (one-time migration)
    marker = await execute("SELECT 1 FROM translation_queue WHERE mal_id='__migrated__'")
    if not marker:
        logging.info("[Startup] Populating translation_queue from existing cache...")
        await execute(
            r"INSERT OR IGNORE INTO translation_queue (mal_id, queue_type, created_at) "
            r"SELECT mal_id, 'meta', timestamp FROM meta_cache WHERE meta LIKE '%_untranslated_description%'"
        )
        await execute(
            r"INSERT OR IGNORE INTO translation_queue (mal_id, queue_type, created_at) "
            r"SELECT mal_id, 'videos', timestamp FROM videos_cache WHERE videos LIKE '%_untranslated_%'"
        )
        await execute(
            "INSERT OR REPLACE INTO translation_queue (mal_id, queue_type, created_at) VALUES ('__migrated__', 'marker', 0)"
        )
        count_after = await execute("SELECT COUNT(*) as cnt FROM translation_queue WHERE mal_id != '__migrated__'")
        logging.info(f"[Startup] Translation queue populated: {count_after[0]['cnt']} entries")
    logging.info(f"Starting Docchi Stremio Addon v{__version__}")
    refresh_task = asyncio.create_task(_refresh_mapping_periodically())
    yield
    refresh_task.cancel()


async def _refresh_mapping_periodically():
    """Re-run load_mapping so Redis mapping keys are reloaded before their TTL runs out."""
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            await asyncio.to_thread(load_mapping)
        except Exception as e:
            logging.warning(f"[Mapping] Periodic refresh failed: {e}")


app = FastAPI(lifespan=lifespan)

# Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    import time as _time
    # Generate short request ID (6 chars) and bind to context
    rid = uuid.uuid4().hex[:6]
    request_id_var.set(rid)
    t0 = _time.time()
    response = await call_next(request)
    if not request.url.path.startswith('/static') and request.url.path != '/favicon.ico':
        elapsed = (_time.time() - t0) * 1000
        logging.info(f"{request.method} {request.url.path} -> {response.status_code} ({elapsed:.0f}ms)")
    return response


# Static files
app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/meta_en/static", StaticFiles(directory="static"), name="static_meta_en")

# Register routers (normal — mal mode)
app.include_router(manifest_router)
app.include_router(catalog_router)
app.include_router(meta_router)
app.include_router(stream_router)
app.include_router(translate_router)

# Register routers with ID mode prefixes
for _id_mode in ('kitsu', 'imdb', 'tvdb'):
    app.include_router(manifest_router, prefix=f"/{_id_mode}")
    app.include_router(catalog_router, prefix=f"/{_id_mode}")
    app.include_router(meta_router, prefix=f"/{_id_mode}")
    app.include_router(stream_router, prefix=f"/{_id_mode}")

# Register routers with VIP prefix (backward compat — imdb mode)
app.include_router(manifest_router, prefix=f"/{Config.VIP_PATH}")
app.include_router(catalog_router, prefix=f"/{Config.VIP_PATH}")
app.include_router(meta_router, prefix=f"/{Config.VIP_PATH}")
app.include_router(stream_router, prefix=f"/{Config.VIP_PATH}")

# Register meta-only English addon
app.include_router(manifest_router, prefix="/meta_en")
app.include_router(meta_router, prefix="/meta_en")


# Template routes
@app.get('/')
@app.get('/configure')
@app.get('/kitsu')
@app.get('/kitsu/configure')
@app.get('/imdb')
@app.get('/imdb/configure')
@app.get('/tvdb')
@app.get('/tvdb/configure')
async def index(request: Request):
    """Render the index/configure page"""
    # Detect ID mode from URL
    path = request.url.path
    id_mode = 'mal'
    for mode in ('kitsu', 'imdb', 'tvdb'):
        if path.startswith(f'/{mode}'):
            id_mode = mode
            break

    prefix = f'/{id_mode}' if id_mode != 'mal' else ''
    manifest_url = f'{Config.PROTOCOL}://{Config.REDIRECT_URL}{prefix}/manifest.json'
    manifest_magnet = f'stremio://{Config.REDIRECT_URL}{prefix}/manifest.json'
    return templates.TemplateResponse(request, "index.html", {
        "logged_in": True,
        "manifest_url": manifest_url,
        "manifest_magnet": manifest_magnet,
        "version": __version__,
        "id_mode": id_mode,
    })


@app.get(f'/{Config.VIP_PATH}')
@app.get(f'/{Config.VIP_PATH}/configure')
async def index_vip(request: Request):
    """Render the VIP index page (backward compat — imdb mode)"""
    manifest_url = f'{Config.PROTOCOL}://{Config.REDIRECT_URL}/{Config.VIP_PATH}/manifest.json'
    manifest_magnet = f'stremio://{Config.REDIRECT_URL}/{Config.VIP_PATH}/manifest.json'
    return templates.TemplateResponse(request, "index.html", {
        "logged_in": True,
        "manifest_url": manifest_url,
        "manifest_magnet": manifest_magnet,
        "version": __version__,
        "id_mode": "imdb",
    })


@app.get('/meta_en')
@app.get('/meta_en/configure')
async def index_meta_en(request: Request):
    """Render the meta-only English addon page"""
    manifest_url = f'{Config.PROTOCOL}://{Config.REDIRECT_URL}/meta_en/manifest.json'
    manifest_magnet = f'stremio://{Config.REDIRECT_URL}/meta_en/manifest.json'
    return templates.TemplateResponse(request, "index_en.html", {
        "logged_in": True,
        "manifest_url": manifest_url,
        "manifest_magnet": manifest_magnet,
        "version": __version__,
        "id_mode": "meta_en",
    })


@app.get('/favicon.ico')
@app.get('/meta_en/favicon.ico')
async def favicon():
    """Render the favicon for the app"""
    return FileResponse("static/favicon.ico")


if __name__ == '__main__':
    import sys as _sys
    if '--clear-cache' in _sys.argv:
        import asyncio
        from app.utils.anime_mapping import _redis_client
        if _redis_client:
            _redis_client.flushdb()
            print("Redis cache cleared")
        from app.db import execute, connection
        if Config.TURSO_URL and Config.TURSO_TOKEN:
            asyncio.run(execute("DELETE FROM meta_cache"))
            print("Turso meta cache cleared")
        else:
            connection.execute("DELETE FROM meta_cache")
            connection.commit()
            print("SQLite meta cache cleared")
        _sys.exit(0)

    import uvicorn
    logging.info(f"Starting Docchi Stremio Addon v{__version__} on http://0.0.0.0:{Config.PORT}")
    uvicorn.run(app, host='0.0.0.0', port=int(Config.PORT), access_log=False)
