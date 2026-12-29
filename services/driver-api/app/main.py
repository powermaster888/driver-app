import logging
import sys
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.database import create_tables
from app.errors import APIError, api_error_handler
from app.routers import auth as auth_router, jobs as jobs_router, status as status_router, uploads as uploads_router, pod as pod_router, cash as cash_router, sync as sync_router, partial as partial_router, stats as stats_router

ODOO_RPC_LOGGER = "app.odoo_client"


def configure_logging() -> None:
    """Emit application INFO logs under uvicorn's default WARNING root logger.

    uvicorn configures its own loggers and leaves the root logger at WARNING
    with no application handler. Without this setup, app.odoo_client latency
    metrics logged at INFO would be dropped during normal startup.
    """
    odoo_logger = logging.getLogger(ODOO_RPC_LOGGER)
    odoo_logger.setLevel(logging.INFO)
    if not any(getattr(handler, "_driver_api_odoo_rpc", False) for handler in odoo_logger.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
        handler._driver_api_odoo_rpc = True
        odoo_logger.addHandler(handler)
    # Keep propagate enabled so pytest caplog can still observe records.


configure_logging()


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    create_tables()
    yield


app = FastAPI(title="Driver API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_exception_handler(APIError, api_error_handler)
app.include_router(auth_router.router, prefix="/api/v1")
app.include_router(jobs_router.router, prefix="/api/v1")
app.include_router(status_router.router, prefix="/api/v1")
app.include_router(uploads_router.router, prefix="/api/v1")
app.include_router(pod_router.router, prefix="/api/v1")
app.include_router(cash_router.router, prefix="/api/v1")
app.include_router(sync_router.router, prefix="/api/v1")
app.include_router(partial_router.router, prefix="/api/v1")
app.include_router(stats_router.router, prefix="/api/v1")


@app.get("/health")
def health():
    try:
        from app.odoo_client import odoo
        # Lightweight connectivity check: authenticate + read model access
        uid = odoo.uid
        # Verify we can actually query stock.picking
        odoo.execute("stock.picking", "search_count", [("id", "=", 0)])
        return {
            "status": "ok",
            "odoo": "connected",
            "version": "2.0.0",
        }
    except Exception as e:
        return {
            "status": "degraded",
            "odoo": f"unreachable: {str(e)[:100]}",
            "version": "2.0.0",
        }
