from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import accounts_config, errors, execution_config, store as store_mod
from . import policy_config
from . import pricing as pricing_mod
from .config import Settings, load_settings
from .errors import ApiError
from .prometheus import PrometheusClient
from .routes import router
from .routes_accounts import router as accounts_router
from .security import guard_if_enabled
from .routes_recommendations import router as recommendations_router
from .routes_pipeline import router as pipeline_router
from .pipeline import Pipeline
from .scaler import Scaler, build_scaler
from .scaling_store import ScalingStore


def create_app(
    settings: Settings | None = None,
    prom: PrometheusClient | None = None,
    pricing: pricing_mod.Pricing | None = None,
    policy: policy_config.PolicyConfig | None = None,
    accounts: accounts_config.AccountsConfig | None = None,
    db=None,  # a Mongo database object; None = connect lazily using AKOA_MONGO_URL
    execution: execution_config.ExecutionConfig | None = None,
    scaler: Scaler | None = None,  # None = built from the execution mode (nothing in dry_run)
) -> FastAPI:
    settings = settings or load_settings()
    pricing = pricing or pricing_mod.load(settings.pricing_file)  # fails fast on a bad pricing.yaml
    policy = policy or policy_config.load()  # fails fast on a bad policy.yaml
    accounts = accounts or accounts_config.load_accounts_config()
    execution = execution or execution_config.load_execution_config()  # fails fast on a bad AKOA_EXECUTION_MODE
    owns_client = prom is None
    prom = prom or PrometheusClient(settings.prometheus_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            await app.state.store.ready()  # indexes + first admin; the API still starts if MongoDB is down
        except ApiError:
            pass  # already logged; retried on the first request that needs the database
        yield
        if owns_client:
            await prom.aclose()

    app = FastAPI(title="AKOA API", version="0.1.0", description="AKOA API: read-only telemetry, cost and recommendations, plus accounts (profile, settings, action history)", lifespan=lifespan)
    app.state.settings = settings
    app.state.prom = prom
    app.state.pricing = pricing
    app.state.policy = policy
    app.state.accounts = accounts
    app.state.store = store_mod.Store(accounts, db)
    app.state.pipeline = Pipeline(
        app.state.store, ScalingStore(app.state.store), scaler or build_scaler(execution.mode, settings.namespace), execution, policy
    )
    app.add_middleware(
        CORSMiddleware, allow_origins=list(settings.cors_origins), allow_methods=["GET", "POST", "PATCH"], allow_headers=["*"]
    )
    errors.install(app)
    store_mod.install_handlers(app)
    guard = [Depends(guard_if_enabled)]  # no-op unless AKOA_REQUIRE_AUTH=true
    app.include_router(router, dependencies=guard)
    app.include_router(recommendations_router, dependencies=guard)
    app.include_router(accounts_router)
    app.include_router(pipeline_router)
    return app


app = create_app()
