"""Code shared by the three processes of the service desk:
  * app.py       web front (pages + REST API), gunicorn
  * engine.py    SLA engine: deadlines, escalations, reminders, outbox -> SQS
  * notifier.py  sends the e-mails, scaled by KEDA on the SQS queue

Everything is read from the environment at call time, so the pure modules
(sla.py, workflow.py, notifications.py) can be imported and tested without AWS.
  * PostgreSQL on Amazon RDS  tickets, history, SLA (password from Secrets Manager, through STS)
  * Amazon S3                 attachments (attachments/<ticket>/<id>/<name>)
  * Amazon SQS                notifications waiting for the notifier
  * Amazon SES (optional)     e-mail delivery
For a laptop or the tests, DATABASE_URL replaces RDS + Secrets Manager.
"""

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from functools import lru_cache

import psycopg
from psycopg.rows import dict_row

import sla

APP_ENV = os.environ.get("APP_ENV", "dev")  # dev | uat | prod, shown in logs and on the pages


class JsonFormatter(logging.Formatter):
    """One JSON object per line: easy to search in the OpenShift console or CloudWatch."""

    def format(self, record):
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "env": APP_ENV,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "event", None)
        for key, value in (extra or {}).items():
            payload[key if key not in payload else f"x_{key}"] = value  # never hide ts, level, msg...
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(name: str) -> logging.Logger:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), handlers=[handler], force=True)
    return logging.getLogger(name)


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"environment variable {name} is required")
    return value


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- AWS
@lru_cache(maxsize=None)
def client(service: str):
    import boto3  # imported here: the unit tests never need it

    return boto3.client(service, region_name=env("AWS_REGION"))


# ---------------------------------------------------------------- PostgreSQL
@lru_cache(maxsize=1)
def _secret(_ttl_bucket: int) -> dict:
    """RDS managed secret, cached 5 minutes so a password rotation is picked up."""
    sm = client("secretsmanager")
    return json.loads(sm.get_secret_value(SecretId=env("DB_SECRET_ARN"))["SecretString"])


def db_conn() -> psycopg.Connection:
    """A new connection. `with db_conn() as conn:` = one transaction, committed at the end.
    Rows come back as dicts. statement_timeout protects the pool of threads from a stuck query."""
    options = f"-c statement_timeout={int(os.environ.get('DB_STATEMENT_TIMEOUT_MS', '15000'))}"
    url = os.environ.get("DATABASE_URL")
    if url:
        return psycopg.connect(url, row_factory=dict_row, connect_timeout=5, options=options)
    creds = _secret(int(time.time() // 300))
    return psycopg.connect(
        host=env("DB_HOST"),
        port=int(env("DB_PORT", "5432")),
        dbname=env("DB_NAME"),
        user=creds["username"],
        password=creds["password"],
        sslmode=env("DB_SSLMODE", "require"),
        connect_timeout=5,
        row_factory=dict_row,
        options=options,
        application_name=f"servicedesk-{os.environ.get('COMPONENT', 'web')}",
    )


# ---------------------------------------------------------------- business calendar
@lru_cache(maxsize=1)
def business_calendar() -> sla.Calendar:
    return sla.Calendar.from_config(
        tz=os.environ.get("BUSINESS_TZ", "Europe/Paris"),
        hours=os.environ.get("BUSINESS_HOURS", "08:00-18:00"),
        days=os.environ.get("BUSINESS_DAYS", "1-5"),
        holidays=os.environ.get("BUSINESS_HOLIDAYS", ""),
    )


def fmt_local(dt: datetime | None) -> str:
    """Date shown to humans (pages, e-mails) in the time zone of the service desk."""
    if dt is None:
        return ""
    return dt.astimezone(business_calendar().tz).strftime("%d/%m/%Y %H:%M")
