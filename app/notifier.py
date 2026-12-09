"""servicedesk, notifier: sends the e-mails of the SQS queue.

Loop: take up to 10 messages from SQS, send each e-mail, record it in
notification_deliveries, delete the message.

  * NOTIFY_MODE=ses : Amazon SES (sender NOTIFY_SENDER, verified identity);
    NOTIFY_MODE=log : the e-mail is only written in the logs (dev, or SES not set up);
  * at least once: a message is deleted only after the e-mail is sent and
    recorded. The record (primary key = notification id) makes a second
    delivery of the same message a no-op ("duplicate");
  * after MAX_RECEIVES failures SQS moves the message to the dead letter queue
    and an alert fires;
  * SIGTERM: stops taking messages, finishes the current batch, exits.
Scaled by KEDA from 0 to N pods on the depth of the queue (published by the engine).
"""

from __future__ import annotations

import os
import signal
import socket
import threading
import time

from prometheus_client import Counter, Histogram, start_http_server

import common
import notifications

log = common.setup_logging("servicedesk-notifier")

POD = socket.gethostname()
MODE = os.environ.get("NOTIFY_MODE", "log")
SENDER = os.environ.get("NOTIFY_SENDER", "")
BASE_URL = os.environ.get("APP_BASE_URL", "")
VISIBILITY_TIMEOUT = int(os.environ.get("VISIBILITY_TIMEOUT", "60"))
MAX_RECEIVES = int(os.environ.get("MAX_RECEIVES", "5"))
HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "/tmp/notifier-heartbeat")
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9090"))

SENT = Counter("itsm_notifications_total", "Notifications handled", ["kind", "result"])
SEND_SECONDS = Histogram("itsm_notification_send_seconds", "Time to send one e-mail",
                         buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10))
LATENCY = Histogram("itsm_notification_latency_seconds", "From the ticket change to the e-mail sent",
                    buckets=(1, 5, 15, 30, 60, 120, 300, 900))

stopping = threading.Event()


def _send(to: list[str], subject: str, body: str) -> tuple[str, str | None]:
    if MODE == "ses":
        if not SENDER:
            raise RuntimeError("NOTIFY_MODE=ses needs NOTIFY_SENDER")
        resp = common.client("sesv2").send_email(
            FromEmailAddress=SENDER,
            Destination={"ToAddresses": to},
            Content={"Simple": {"Subject": {"Data": subject, "Charset": "UTF-8"},
                                "Body": {"Text": {"Data": body, "Charset": "UTF-8"}}}},
        )
        return "ses", resp.get("MessageId")
    log.info("e-mail (log mode, not sent)", extra={"event": {"event": "email", "to": to, "subject": subject,
                                                              "body": body}})
    return "log", None


def deliver(msg: dict) -> str:
    """Sends one notification. Returns 'sent' or 'duplicate'. Raises if it must be retried."""
    with common.db_conn() as conn:
        if conn.execute("SELECT 1 FROM notification_deliveries WHERE notification_id = %s", (msg["id"],)).fetchone():
            return "duplicate"
    subject, body = notifications.render(msg, BASE_URL)
    t0 = time.time()
    channel, provider_id = _send(msg["to"], subject, body)
    SEND_SECONDS.observe(time.time() - t0)
    with common.db_conn() as conn:
        conn.execute("""INSERT INTO notification_deliveries (notification_id, ticket_ref, kind, recipients, subject,
                        channel, provider_id) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                     (msg["id"], msg["ticket"], msg["kind"], msg["to"], subject, channel, provider_id))
        created = conn.execute("SELECT created_at FROM outbox WHERE notification_id = %s", (msg["id"],)).fetchone()
    if created:
        LATENCY.observe(max(0.0, (common.utcnow() - created["created_at"]).total_seconds()))
    return "sent"


def _on_sigterm(signum, _frame):
    log.info("signal %s received: finishing the current batch, then exit", signum)
    stopping.set()


def main():
    signal.signal(signal.SIGTERM, _on_sigterm)
    signal.signal(signal.SIGINT, _on_sigterm)
    start_http_server(METRICS_PORT)
    queue_url = common.env("QUEUE_URL")
    sqs = common.client("sqs")
    log.info("notifier started on %s, mode %s, queue %s", POD, MODE, queue_url)

    while not stopping.is_set():
        with open(HEARTBEAT_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(time.time()))
        try:
            resp = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=20,
                                       VisibilityTimeout=VISIBILITY_TIMEOUT,
                                       MessageSystemAttributeNames=["ApproximateReceiveCount"])
        except Exception as exc:  # noqa: BLE001
            log.warning("receive failed, retrying in 5 s: %s", exc)
            stopping.wait(5)
            continue
        for m in resp.get("Messages", []):
            receive_count = int(m.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
            try:
                msg = notifications.parse(m["Body"])
            except notifications.InvalidMessage as exc:
                log.error("invalid message dropped: %s", exc)
                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])
                SENT.labels("invalid", "invalid").inc()
                continue
            try:
                result = deliver(msg)
            except Exception:  # noqa: BLE001  (SES throttling, RDS failover...): SQS will retry
                log.exception("notification %s failed (attempt %s/%s)", msg["id"], receive_count, MAX_RECEIVES)
                SENT.labels(msg["kind"], "retry").inc()
                continue
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])
            SENT.labels(msg["kind"], result).inc()
            log.info("notification handled", extra={"event": {"event": "notified", "id": msg["id"],
                                                               "ticket": msg["ticket"], "kind": msg["kind"],
                                                               "result": result, "pod": POD}})
    log.info("notifier stopped cleanly")


if __name__ == "__main__":
    main()
