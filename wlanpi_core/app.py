"""FastAPI application factory and lifecycle management."""

import asyncio
import grp
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from wlanpi_core.__version__ import __license__, __license_url__, __version__
from wlanpi_core.api.api_v1.api import api_router
from wlanpi_core.api.oauth_api import router as oauth_router
from wlanpi_core.api.oauth_internal_api import router as oauth_internal_router
from wlanpi_core.constants import (
    CONFIG_DIR,
    CREATE_MONITOR_PAIRS_DEFAULT,
    CREATE_MONITOR_PAIRS_UNINIT,
    CURRENT_CONFIG_FILE,
    HOME_DIR,
    MODE_FILE,
    MONITOR_IFACE_PREFIX,
    SECRETS_DIR,
    SUPPORTED_MODELS,
)
from wlanpi_core.core.auth import (
    AUTH_CLOCK_MESSAGE,
    PAM_CLIENT_DEVICE_ID,
    AuthClockNotSetError,
)
from wlanpi_core.core.config import (
    settings,
    wlan_management_is_manual,
)
from wlanpi_core.core.database import DatabaseError, DatabaseManager
from wlanpi_core.core.logging import configure_logging, get_logger
from wlanpi_core.core.middleware import ActivityMiddleware
from wlanpi_core.core.oauth import (
    cleanup_expired,
    database_is_busy,
    ensure_first_party_clients,
    oauth_http_exception_handler,
)
from wlanpi_core.core.rate_limit import API_LIMIT, new_rate_limiter, rate_limit
from wlanpi_core.core.security import SecurityInitError, SecurityManager
from wlanpi_core.core.system import SystemManager
from wlanpi_core.core.token import AUTH_CLOCK_NOT_SET, TokenManager
from wlanpi_core.models.network_config_errors import ConfigMalformedError
from wlanpi_core.services.platform_cache import boot_model
from wlanpi_core.utils.homedir import ensure_wlanpi_home_data_dirs
from wlanpi_core.utils.network_config import (
    activate_config,
    get_config,
    interfaces_in_root,
    recover_current_config,
)
from wlanpi_core.views.api import router as views_router


async def auth_clock_not_set_handler(request: Request, exc: Exception) -> JSONResponse:
    """Return a 503 response when the auth clock is not set."""
    return JSONResponse(
        status_code=503,
        content={"error": AUTH_CLOCK_NOT_SET, "message": AUTH_CLOCK_MESSAGE},
    )


# Tables the health check requires; a missing one makes it recreate the database.
CRITICAL_TABLES = [
    "signing_keys",
    "tokens",
    "devices",
    "oauth_clients",
    "oauth_pending_requests",
    "oauth_authorization_codes",
    "oauth_grants",
    "oauth_refresh_tokens",
    "oauth_access_tokens",
]


class ApplicationHealthManager:
    """Manager for monitoring and recovering application health."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.log = get_logger(__name__)
        self.health_check_interval = 300
        self._health_check_task: asyncio.Task[Any] | None = None
        self._lock = asyncio.Lock()

    async def start_health_checks(self) -> None:
        """Start the health check loop."""
        self._health_check_task = asyncio.create_task(self._health_check_loop())
        self.log.debug("Application health monitoring started")

    async def stop_health_checks(self) -> None:
        """Stop the health check loop."""
        if self._health_check_task and not self._health_check_task.done():
            self._health_check_task.cancel()
            try:
                await self._health_check_task
            except asyncio.CancelledError:
                pass
        self.log.debug("Application health monitoring stopped")

    async def _health_check_loop(self) -> None:
        """Periodically check application health and recover if needed."""
        while True:
            try:
                await asyncio.sleep(self.health_check_interval)
                await self._check_application_health()
                await self._cleanup_oauth()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.log.error(f"Health check failed: {e}")

    async def _cleanup_oauth(self) -> None:
        """Delete expired OAuth rows and idle DCR clients."""
        db_manager = getattr(self.app.state, "db_manager", None)
        if db_manager is None:
            return
        try:
            counts = await cleanup_expired(db_manager)
        except Exception as e:
            self.log.error(f"OAuth cleanup failed: {e}")
            return
        if any(counts.values()):
            self.log.info(f"OAuth cleanup removed {counts}")

    async def _check_application_health(self) -> None:
        """Check health of all application components."""
        async with self._lock:
            if (
                not hasattr(self.app.state, "security_manager")
                or self.app.state.security_manager is None
            ):
                self.log.error("Security manager missing, attempting recovery")
                try:
                    self.app.state.security_manager = SecurityManager()
                    self.log.info("Security manager successfully recovered")
                except Exception as e:
                    self.log.error(
                        f"Failed to recover security manager: {e}", exc_info=True
                    )

            if hasattr(self.app.state, "db_manager"):
                try:
                    async with self.app.state.db_manager.session() as session:
                        try:
                            critical_tables = CRITICAL_TABLES
                            missing_tables = []
                            for table in critical_tables:
                                result = await session.execute(
                                    text(
                                        "SELECT name FROM sqlite_master WHERE type='table' AND name=:table_name"
                                    ),
                                    {"table_name": table},
                                )
                                if not result.scalar_one_or_none():
                                    missing_tables.append(table)
                            if missing_tables:
                                self.log.error("Schema verification failes")
                                raise Exception(
                                    f"Required tables missing: {', '.join(missing_tables)}"
                                )
                            self.log.debug("Database schema verified - tables exist")
                        except Exception as schema_error:
                            self.log.error(
                                f"Database schema error: {schema_error}, recreating tables"
                            )
                            try:
                                if hasattr(self.app.state, "db_manager"):
                                    try:
                                        await self.app.state.db_manager.cleanup()
                                    except Exception as cleanup_error:
                                        self.log.warning(
                                            f"Error during database cleanup: {cleanup_error}"
                                        )

                                self.log.info("Creating new database manager instance")
                                self.app.state.db_manager = DatabaseManager()

                                db_initialized = await self.app.state.db_manager.initialize_with_retry()
                                if db_initialized:
                                    self.log.info(
                                        "Database successfully reset and initialized"
                                    )
                                    if hasattr(self.app.state, "token_manager"):
                                        self.log.info(
                                            "Recreating token manager after database reset"
                                        )
                                        self.app.state.token_manager = TokenManager(
                                            self.app.state
                                        )
                                else:
                                    self.log.error(
                                        "Database reset failed - application may be in inconsistent state"
                                    )
                            except Exception as init_error:
                                self.log.error(
                                    f"Failed to recreate database tables: {init_error}"
                                )
                                await self.app.state.db_manager.initialize_with_retry()
                    self.log.debug("Database connection healthy")
                except Exception as e:
                    self.log.error(
                        f"Database connection unhealthy: {e}, attempting recovery"
                    )
                    try:
                        await self.app.state.db_manager.initialize_with_retry()
                        self.log.info("Database connection successfully recovered")
                    except Exception as recovery_error:
                        self.log.error(
                            f"Failed to recover database connection: {recovery_error}"
                        )

            if (
                not hasattr(self.app.state, "token_manager")
                or self.app.state.token_manager is None
            ):
                if hasattr(self.app.state, "security_manager") and hasattr(
                    self.app.state, "db_manager"
                ):
                    self.log.error("Token manager missing, attempting recovery")
                    try:
                        self.app.state.token_manager = TokenManager(self.app.state)
                        self.log.info("Token manager successfully recovered")
                    except Exception as e:
                        self.log.error(f"Failed to recover token manager: {e}")


class CriticalInitializationError(RuntimeError):
    """Raised when a critical component fails to initialize.

    It aborts the ASGI lifespan so systemd sees a failed start, not a half-initialized service.
    """


class InitializationManager:
    """Manager for application initialization with retry mechanisms."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.max_retries = 3
        self.initial_retry_delay = 2.0
        self.log = get_logger(__name__)
        self.initialized = False

    async def check_system_readiness(self) -> bool:
        """Check if the system is ready for application initialization."""
        try:
            wlanpi_gid = grp.getgrnam("wlanpi").gr_gid
            self.log.debug(f"Found wlanpi group with GID: {wlanpi_gid}")
        except KeyError:
            existing_groups = [g.gr_name for g in grp.getgrall()]
            self.log.error(
                f"Required group 'wlanpi' does not exist! Available groups: {', '.join(existing_groups)}"
            )
            return False

        # ~/.local/share is shared with other wlanpi apps: reclaim it before root creates anything under it.
        ensure_wlanpi_home_data_dirs(HOME_DIR)

        try:
            secrets_dir = Path(SECRETS_DIR)
            parent_dir = secrets_dir.parent

            if not parent_dir.exists():
                self.log.info(f"Creating parent directory {parent_dir}")
                try:
                    parent_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
                    self.log.debug(
                        f"Successfully created parent directory {parent_dir}"
                    )
                except PermissionError as e:
                    self.log.error(
                        f"FATAL: Permission denied creating {parent_dir}. "
                        f"Ensure the process is running with appropriate privileges. Error: {e}"
                    )
                    return False
                except Exception as e:
                    self.log.error(
                        f"FATAL: Failed to create parent directory {parent_dir}: {e}"
                    )
                    return False

            test_file = parent_dir / f".wlanpi_boot_test_{int(time.time())}"
            try:
                test_file.write_text("test")
                test_file.unlink()
                self.log.debug(f"Filesystem check successful on {parent_dir}")
            except Exception as e:
                self.log.error(
                    f"FATAL: Filesystem not writable at {parent_dir}: {e}. "
                    f"Check disk space, permissions, and filesystem health."
                )
                return False

            config_dir = Path(CONFIG_DIR)
            parent_dir = config_dir.parent

            if not parent_dir.exists():
                self.log.info(f"Creating parent directory {parent_dir}")
                try:
                    parent_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
                    self.log.debug(
                        f"Successfully created parent directory {parent_dir}"
                    )
                except PermissionError as e:
                    self.log.error(
                        f"FATAL: Permission denied creating {parent_dir}. "
                        f"Ensure the process is running with appropriate privileges. Error: {e}"
                    )
                    return False
                except Exception as e:
                    self.log.error(
                        f"FATAL: Failed to create parent directory {parent_dir}: {e}"
                    )
                    return False

            try:
                config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                current_config_file = Path(CURRENT_CONFIG_FILE)
                current_config_file.touch(mode=0o700, exist_ok=True)
            except PermissionError as e:
                self.log.error(
                    f"FATAL: Permission denied creating network config store at {config_dir}: {e}"
                )
                return False
            except Exception as e:
                self.log.error(f"FATAL: Failed to create network config store: {e}")
                return False

            self.log.info("Checking if default config exists")
            try:
                get_config("default")
                self.log.info("Default config ok")
            except Exception as e:
                # Not fatal: Core stays up so the API can repair the config instead of restart-looping.
                self.log.error(f"Default network configuration is unusable: {e}")

            return True
        except Exception as e:
            self.log.error(f"System readiness check failed: {e}")
            return False

    def _is_classic_mode(self) -> bool:
        """Check if wlanpi-state file contains 'classic' mode."""
        try:
            mode_file = Path(MODE_FILE)
            if mode_file.exists():
                mode_content = mode_file.read_text().strip()
                is_classic = mode_content == "classic"
                if not is_classic:
                    self.log.info(
                        f"WLAN Pi mode is '{mode_content}', not 'classic'. Skipping namespace operations."
                    )
                return is_classic
            else:
                self.log.warning(
                    f"Mode file {MODE_FILE} does not exist. Skipping namespace operations."
                )
                return False
        except Exception as e:
            self.log.warning(
                f"Failed to read mode file {MODE_FILE}: {e}. Skipping namespace operations."
            )
            return False

    async def _initialize_network_namespaces(self) -> None:
        """Initialize network namespaces/configs. Non-blocking - failures don't stop core startup."""
        if wlan_management_is_manual():
            self.log.info(
                "WLAN_MANAGEMENT=manual; skipping Wi-Fi initialization and monitor pairs"
            )
            return

        if not self._is_classic_mode():
            self.log.info(
                "Exiting network namespace initialization (not in classic mode)"
            )
            return

        try:
            try:
                current_config = recover_current_config()
            except ConfigMalformedError as cme:
                self.log.error(
                    f"Current configuration is malformed: {cme.message}. Using default."
                )
                current_config = "default"
            except FileNotFoundError:
                self.log.warning("No current network configuration found")
                current_config = "default"
            except Exception as e:
                self.log.error(f"Unexpected error getting current config: {e}")
                return

            if current_config == "default" or not current_config:
                try:
                    success = activate_config("default", override_active=True)
                    if not success:
                        self.log.warning(
                            "Failed to activate default config (non-critical)"
                        )
                    else:
                        self.log.info("Default config activated successfully")
                except Exception as e:
                    self.log.error(
                        f"Error activating default config: {e} (non-critical, continuing)"
                    )

                if CREATE_MONITOR_PAIRS_DEFAULT:
                    try:
                        system_initialized = await self._initialize_system_manager(
                            MONITOR_IFACE_PREFIX, exclusions=[]
                        )
                        if not system_initialized:
                            self.log.warning(
                                "System manager initialization failed (non-critical)"
                            )
                    except Exception as e:
                        self.log.error(
                            f"Error initializing system manager: {e} (non-critical, continuing)"
                        )
            else:
                model = boot_model()
                if model not in SUPPORTED_MODELS:
                    self.log.warning(
                        f"Model {model} is not supported, using default configuration"
                    )
                    try:
                        success = activate_config("default", override_active=True)
                        if not success:
                            self.log.warning(
                                "Failed to activate default config (non-critical)"
                            )
                        else:
                            self.log.info("Default config activated successfully")
                    except Exception as e:
                        self.log.error(
                            f"Error activating default config: {e} (non-critical, continuing)"
                        )

                    if CREATE_MONITOR_PAIRS_DEFAULT:
                        try:
                            system_initialized = await self._initialize_system_manager(
                                MONITOR_IFACE_PREFIX, exclusions=[]
                            )
                            if not system_initialized:
                                self.log.warning(
                                    "System manager initialization failed (non-critical)"
                                )
                        except Exception as e:
                            self.log.error(
                                f"Error initializing system manager: {e} (non-critical, continuing)"
                            )
                else:
                    self.log.info(
                        f"Activating current network configuration: {current_config}"
                    )
                    try:
                        success = activate_config(current_config, override_active=True)
                        if not success:
                            self.log.warning(
                                f"Failed to activate configuration {current_config} (non-critical)"
                            )
                        else:
                            self.log.info(
                                f"Config {current_config} activated successfully"
                            )
                    except Exception as e:
                        self.log.error(
                            f"Error activating config {current_config}: {e} (non-critical, continuing)"
                        )

                    if CREATE_MONITOR_PAIRS_UNINIT:
                        try:
                            interfaces_in_root(current_config)
                            system_initialized = await self._initialize_system_manager(
                                MONITOR_IFACE_PREFIX, exclusions=[]
                            )
                            if not system_initialized:
                                self.log.warning(
                                    "System manager initialization failed (non-critical)"
                                )
                        except Exception as e:
                            self.log.error(
                                f"Error initializing system manager: {e} (non-critical, continuing)"
                            )

        except Exception as e:
            self.log.error(
                f"Unexpected error during network namespace initialization: {e} (non-critical, continuing)",
                exc_info=True,
            )

    async def initialize_components(self) -> bool:
        """Initialize all application components with proper sequencing and retry.

        Critical components (system readiness, security, database) must succeed
        or this raises CriticalInitializationError to fail the ASGI lifespan.
        Non-critical components (token manager) degrade to limited functionality
        without aborting startup.
        """
        if not await self.check_system_readiness():
            self.log.error("System not ready for initialization")
            raise CriticalInitializationError("System not ready for initialization")

        await self._initialize_network_namespaces()

        security_initialized = await self._initialize_security_manager()
        if not security_initialized:
            self.log.error("Security initialization failed - cannot proceed")
            raise CriticalInitializationError("Security manager initialization failed")

        database_initialized = await self._initialize_database()
        if not database_initialized:
            self.log.error(
                "Database initialization failed - cannot proceed with token management"
            )
            raise CriticalInitializationError("Database initialization failed")

        token_initialized = await self._initialize_token_manager()
        if not token_initialized:
            self.log.warning(
                "Token manager initialization failed - some functionality will be limited"
            )

        self.initialized = True
        self.log.info("All components initialized ...")
        return True

    async def _initialize_security_manager(self) -> bool:
        """Initialize the security manager with retry."""
        for attempt in range(1, self.max_retries + 1):
            try:
                self.app.state.security_manager = SecurityManager()
                self.log.info("Security manager initialized successfully")
                return True
            except SecurityInitError as e:
                self.log.error(
                    f"Security manager initialization failed (attempt {attempt}/{self.max_retries}): {e}"
                )
                if attempt < self.max_retries:
                    retry_delay = self.initial_retry_delay * (2 ** (attempt - 1))
                    self.log.info(
                        f"Retrying security initialization in {retry_delay} seconds..."
                    )
                    await asyncio.sleep(retry_delay)
                else:
                    self.log.error(
                        "Security manager initialization failed after all retry attempts"
                    )
                    return False
            except Exception as e:
                self.log.error(f"Unexpected error during security initialization: {e}")
                return False
        return False

    async def _initialize_database(self) -> bool:
        """Initialize the database manager with retry."""
        try:
            self.app.state.db_manager = DatabaseManager()
            db_initialized = await self.app.state.db_manager.initialize_with_retry()
            if db_initialized:
                self.log.info("Database manager initialized successfully")
                return True
            else:
                self.log.error("Database initialization failed after multiple attempts")
                return False
        except Exception as e:
            self.log.error(f"Unexpected error creating database manager: {e}")
            return False

    async def _initialize_token_manager(self) -> bool:
        """Initialize the token manager."""
        try:
            self.app.state.token_manager = TokenManager(self.app.state)
            # ponytail: token rows are never pruned; add cleanup if table growth shows on devices.
            self.log.debug("Token manager initialized successfully")
        except Exception as e:
            self.log.error(f"Token manager initialization failed: {e}")
            return False
        await self._revoke_pam_client_tokens()
        await self._preseed_oauth_clients()
        return True

    async def _preseed_oauth_clients(self) -> None:
        """Create the first-party OAuth clients; failure only limits OAuth."""
        try:
            await ensure_first_party_clients(self.app.state.db_manager)
        except Exception as e:
            self.log.warning(f"Could not preseed OAuth clients: {e}")

    async def _revoke_pam_client_tokens(self) -> None:
        """Revoke the WebUI's PAM tokens so only fresh getjwt (HMAC) ones work.

        Older cores let any bearer mint the reserved `wlanpi-webui` id; the WebUI re-mints after a 401.
        """
        try:
            count = await self.app.state.token_manager.revoke_device_tokens(
                PAM_CLIENT_DEVICE_ID
            )
            self.log.info(f"Revoked {count} {PAM_CLIENT_DEVICE_ID} token(s)")
        except Exception as e:
            self.log.warning(f"Could not revoke {PAM_CLIENT_DEVICE_ID} tokens: {e}")

    async def _initialize_system_manager(
        self, iface_name: str, exclusions: list[str] | None = None
    ) -> bool:
        """Initialize the system manager."""
        if exclusions is None:
            exclusions = []
        try:
            self.app.state.system_manager = SystemManager(
                iface_name, exclusions=exclusions
            )
            self.log.debug("System manager initialized succcessfully")
            return True
        except Exception as e:
            self.log.error(f"System manager initialization failed: {e}")
            return False


def create_app(debug: bool = False) -> FastAPI:
    """Create and configure the FastAPI application."""
    configure_logging(debug_mode=debug)
    log = get_logger(__name__)

    if debug:
        log.debug("Starting application in DEBUG mode")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        log.info("Starting application initialization")
        app.state.initialization_manager = InitializationManager(app)
        app.state.health_manager = ApplicationHealthManager(app)

        await app.state.initialization_manager.initialize_components()

        log.info("Application successfully initialized")
        await app.state.health_manager.start_health_checks()

        yield

        log.info("Application shutting down")
        if hasattr(app.state, "health_manager"):
            await app.state.health_manager.stop_health_checks()

        system_manager = getattr(app.state, "system_manager", None)
        if system_manager is not None:
            try:
                system_manager.stop()
            except Exception as e:
                log.error(f"Error stopping system manager: {e}")

        from wlanpi_core.api.api_v1.endpoints.streaming_api import (
            manager as capture_manager,
        )

        await capture_manager.shutdown_all()

        if hasattr(app.state, "db_manager"):
            try:
                await app.state.db_manager.cleanup()
                log.info("Database connections cleaned up")
            except Exception as e:
                log.error(f"Error cleaning up database connections: {e}")

    app = FastAPI(
        title=settings.PROJECT_NAME,
        description=settings.PROJECT_DESCRIPTION,
        version=__version__,
        license_info={"name": __license__, "url": __license_url__},
        docs_url="/docs",
        redoc_url=None,
        openapi_url=f"{settings.API_V1_STR}/openapi.json",
        openapi_tags=settings.TAGS_METADATA,
        debug=debug,
        lifespan=lifespan,
    )

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            tags=app.openapi_tags,
        )
        schema["externalDocs"] = {
            "description": "API Integration Guide (workflows & worked examples)",
            "url": "https://github.com/WLAN-Pi/wlanpi-core/blob/main/docs/API-INTEGRATION-GUIDE.md",
        }
        components = schema.setdefault("components", {})
        security_schemes = components.setdefault("securitySchemes", {})
        security_schemes["HmacSignature"] = {
            "type": "apiKey",
            "in": "header",
            "name": "X-Request-Signature",
            "description": (
                "HMAC-SHA256 hex digest of canonical request "
                "(method, path, query, body). Localhost callers only."
            ),
        }
        token_path = f"{settings.API_V1_STR}/auth/token"
        token_post = schema.get("paths", {}).get(token_path, {}).get("post")
        if token_post is not None:
            token_post["security"] = [
                {"HmacSignature": []},
                {"HTTPBearer": []},
            ]
        # These routes turn request validation errors into 400 (InternalOAuthRoute).
        for path, operations in schema.get("paths", {}).items():
            if path.startswith(f"{settings.API_V1_STR}/oauth/internal/"):
                for operation in operations.values():
                    operation["responses"].pop("422", None)
        ws_path = f"{settings.API_V1_STR}/streaming/capture"
        schema.setdefault("paths", {})[ws_path] = {
            "get": {
                "tags": ["streaming"],
                "summary": "Packet capture WebSocket",
                "description": (
                    "Upgrade to WebSocket for live Wi-Fi capture. First message must "
                    'authenticate: `{"command": "auth", "token": "<JWT>"}` '
                    "(no tokens in the URL; failure closes with code 4401). Send "
                    "JSON text commands (`get_supported_frequencies`, `configure`, "
                    "`start`, `stop`, `subscribe`, `unsubscribe`, `list_sessions`); "
                    "receive JSON events and binary pcapng frames. `start` returns "
                    "a session_id other authenticated clients can subscribe to "
                    "read-only; only the owner controls the capture. The token "
                    "is verified again before every command and every 30s; once "
                    "it is revoked or expired the socket closes with code 4401."
                ),
                "operationId": "streaming_capture_websocket",
                "responses": {
                    "101": {
                        "description": "Switching Protocols — WebSocket capture session",
                    }
                },
            }
        }
        app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = custom_openapi  # type: ignore[method-assign]

    @app.exception_handler(DatabaseError)
    async def database_error_handler(
        request: Request, exc: DatabaseError
    ) -> JSONResponse:
        log.error(f"Database error: {exc}", exc_info=True)
        return JSONResponse(
            status_code=503, content={"detail": "Service temporarily unavailable"}
        )

    @app.exception_handler(OperationalError)
    async def database_busy_handler(
        request: Request, exc: OperationalError
    ) -> JSONResponse:
        if not database_is_busy(exc):
            raise exc
        return JSONResponse(
            status_code=503,
            content={"detail": "Service temporarily unavailable"},
            headers={"Retry-After": "1"},
        )

    app.add_exception_handler(AuthClockNotSetError, auth_clock_not_set_handler)

    @app.exception_handler(StarletteHTTPException)
    async def oauth_http_error_handler(
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        """Unknown paths under /oauth/ answer in RFC 6749 form, not FastAPI's."""
        return await oauth_http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # `input` repeats the request, which can hold credentials (#272); `ctx` and a length message give its size.
        detail = []
        for error in exc.errors():
            msg = error["msg"]
            if error["type"] in ("too_long", "too_short"):
                msg = msg.partition(", not ")[0]
            detail.append({"type": error["type"], "loc": error["loc"], "msg": msg})
        return JSONResponse(status_code=422, content={"detail": detail})

    @app.exception_handler(SecurityInitError)
    async def security_error_handler(
        request: Request, exc: SecurityInitError
    ) -> JSONResponse:
        log.error(f"Security initialization error: {exc}", exc_info=True)
        return JSONResponse(
            status_code=503, content={"detail": "Security system unavailable"}
        )

    app.state.rate_limiter = new_rate_limiter()
    app.add_middleware(ActivityMiddleware)

    app.include_router(
        api_router,
        prefix=settings.API_V1_STR,
        dependencies=[Depends(rate_limit(API_LIMIT, scope="api_v1"))],
    )
    app.state.endpoints = [
        {
            "path": route.path,
            "methods": "".join(list(route.methods or [])),
            "description": route.description.split("\n")[0],
        }
        for route in app.routes
        if isinstance(route, APIRoute)
    ]

    # Outside api_router: the WebUI's calls get their own budget, not 90/minute.
    app.include_router(
        oauth_internal_router, prefix=f"{settings.API_V1_STR}/oauth/internal"
    )
    app.include_router(oauth_router)
    app.include_router(views_router)

    app.mount(
        "/static",
        StaticFiles(directory=settings.base_dir / "static"),
        name="static",
    )

    return app
