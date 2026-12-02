from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    app_seed_defaults: bool = False
    event_timezone: str = "Europe/Madrid"

    database_url: str = "postgresql+psycopg://bss_timecollection:change-me@db:5432/bss_timecollection"
    database_admin_test_enabled: bool = False

    oracle_enabled: bool = False
    # Separate Oracle interval route; both switches are opt-in and default off.
    oracle_activity_enabled: bool = False
    oracle_activity_transmission_enabled: bool = False
    oracle_activity_batch_size: int = 20
    oracle_activity_factory_perimeter_enabled: bool = False
    # Explicit installation scope, never an employee roster. Empty is the
    # existing manual/legacy mode. Company scope is separately factory-wide.
    oracle_activity_automatic_factory: str = ""
    # Deprecated compatibility input. Scope comes from the live terminal mapping.
    oracle_activity_automatic_terminals: str = ""
    oracle_activity_automatic_company: bool = False
    oracle_activity_automatic_cutover: str = ""
    oracle_base_url: str = "https://fa-eocc-dev2-saasfaprod1.fa.ocs.oraclecloud.com"
    oracle_api_path: str = "/hcmRestApi/resources/11.13.18.05/timeEventRequests"
    oracle_source_id: str = "HUT_TCD_SUPP1"
    # Local event/terminal metadata; Oracle serialization uses its fixed BADGE contract.
    oracle_reporter_id_type: str = "BADGE"
    oracle_auth_mode: str = "basic"
    oracle_username: str = ""
    oracle_password: str = ""
    oracle_bearer_token: str = ""
    oracle_timeout_seconds: float = 15.0
    oracle_rest_framework_version: str = "4"
    oracle_credentials_file: str = "/run/secrets/oracle/oracle_credentials.json"

    terminal_cookie_secure: bool = False
    terminal_session_days: int = 365
    terminal_pairing_minutes: int = 10

    admin_username: str = "admin"
    admin_password_hash: str = ""
    admin_session_secret: str = ""
    admin_session_hours: int = 8
    admin_cookie_secure: bool = False
    admin_login_max_attempts: int = 5
    admin_login_window_seconds: int = 300

    perimeter_sqlserver_credentials_file: str = "/run/secrets/perimeter_sqlserver.json"
    perimeter_external_max_age_hours: int = 12
    perimeter_external_sync_seconds: float = 30.0
    perimeter_external_sync_batch_size: int = 500
    person_badge_sync_seconds: float = 180.0

    worker_poll_seconds: float = 3.0
    worker_stale_sending_seconds: int = 300
    # Optional operator-authorized event batch; when set it takes precedence over the cutoff.
    oracle_delivery_event_allowlist: str = ""
    # UTC creation cutoff for controlled recovery of the live CT104 event queue.
    # Older pending rows remain local and must never be claimed automatically.
    oracle_delivery_created_after: str = ""

    operational_metrics_token: str = ""
    operational_statement_timeout_ms: int = 750
    worker_heartbeat_seconds: int = 10
    worker_heartbeat_stale_seconds: int = 45

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
