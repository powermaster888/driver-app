from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "sqlite:///./driver_api.db"
    jwt_secret: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expire_days: int = 30
    odoo_url: str = "https://hlm260321.odoo.com"
    odoo_db: str = "hlm260321"
    odoo_username: str = ""
    odoo_api_key: str = ""
    # Seconds to wait for each Odoo XML-RPC request. Override with DRIVER_API_ODOO_TIMEOUT.
    odoo_timeout: float = 60.0
    upload_max_bytes: int = 10_485_760  # 10MB
    upload_dir: str = "./uploads"

    model_config = {"env_prefix": "DRIVER_API_", "env_file": ".env"}


settings = Settings()
