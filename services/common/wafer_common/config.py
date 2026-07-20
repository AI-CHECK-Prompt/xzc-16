from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas"
    minio_endpoint: str = "minio:9000"
    minio_access: str = "minioadmin"
    minio_secret: str = "minioadmin"
    minio_bucket: str = "wafer-maps"
    s14f1_dir: str = "/share"
    log_level: str = "INFO"

    class Config:
        env_prefix = ""
        case_sensitive = False


settings = Settings()
