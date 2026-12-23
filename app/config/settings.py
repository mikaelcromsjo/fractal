# app/infrastructure/db/session.py

from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    ENV: str = "development"
    DATABASE_URL: str  # will be read from .env or environment variable
    TEST_DATABASE_URL: str
    GROUP_SIZE_DEFAULT: int = 7
    PROPOSALS_PER_USER_DEFAULT: int = 2
    ROUND_TIME_DEFAULT: int = 10
#    public_base_url: str = "https://temptingly-breechless-venessa.ngrok-free.dev"
#    public_base_wss_url: str = "wss://temptingly-breechless-venessa.ngrok-free.dev"
    public_base_url: str = "https://fractal.ia-ai.se"
    public_base_wss_url: str = "wss://fractal.ia-ai.se"
    bot_username: str = "FractalCircleBot"
    bot_token: str

    # Meetings. All have defaults so the existing production env still loads.
    # APP_SECRET signs host/attendee links: it must be set outside development.
    APP_SECRET: str = ""
    # Email via plain SMTP. Empty SMTP_HOST = write emails to the `outbox` table only.
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    EMAIL_FROM: str = ""
    # Video per Circle (self-hosted Jitsi, see deploy/jitsi/README.md). All three empty = the Jitsi option is
    # unavailable (the host form disables it, meetings fall back to a pasted link or no video).
    JITSI_DOMAIN: str = ""        # e.g. meet.ia-ai.se (host name only, no https://)
    JITSI_APP_ID: str = ""        # the JWT iss/aud, "fractal"
    JITSI_JWT_SECRET: str = ""    # the shared HS256 secret; never logged, never sent to a browser
    # Heartbeat file read by deploy/jitsi/ondemand.sh (host cron): "start Jitsi, a call is coming".
    JITSI_WAKE_FILE: str = "/dbdata/jitsi_wanted.json"

    class Config:
        env_file = ".env"
        extra = "ignore"  # a shared .env may carry settings this app does not read

settings = Settings()