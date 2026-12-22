"""Settings from the environment. Do not hard-code values here."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"
    log_level: str = "INFO"

    database_url: str = "postgresql+psycopg://maex:change_me@db:5432/maex_agent"
    agent_api_token: str = "change_me_long_random"

    tenant_name: str = "Pilotbetrieb"
    tenant_timezone: str = "Europe/Berlin"
    team_phone: str = "+49000000000"
    max_call_seconds: int = 420

    # Cold path: n8n and dispatcher (docs/03 §outbox, docs/11 §events)
    n8n_webhook_url: str = "http://n8n:5678/webhook/maex"
    n8n_basic_auth_user: str = ""
    n8n_basic_auth_password: str = ""
    n8n_timeout_seconds: float = 10.0
    dispatcher_interval_seconds: float = 5.0
    dispatcher_batch: int = 20
    # Print bridge in the restaurant (T-4.6): empty means /v1/kitchen/* is closed.
    kitchen_bridge_token: str = ""
    # Tenant the token is valid for; without it /v1/kitchen/* is closed. Any
    # other tenant_id is rejected: one token never opens everybody's tickets.
    kitchen_bridge_tenant_id: str = ""

    menu_fuzzy_threshold_high: float = 0.72
    menu_fuzzy_threshold_low: float = 0.45

    # Call log (docs/17): retention period of the CSV in days, D10
    call_log_retention_days: int | None = None


settings = Settings()
