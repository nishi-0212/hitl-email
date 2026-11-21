"""Email delivery. Every send carries an idempotency key so a retry after an
ambiguous failure (e.g. crash after the provider accepted it) never double-sends."""
import json
import os
import smtplib
import time
import uuid
from email.message import EmailMessage

from .llm import PermanentError, TransientError


class OutboxSender:
    """Writes .eml files to a local outbox directory (default; safe for demos).

    Failure injection via recipient address:
      user+flaky@...  -> first 2 attempts fail transiently
      user+bounce@... -> permanent failure (mailbox does not exist)
    """
    name = "outbox"

    def __init__(self, outbox_dir):
        self.dir = outbox_dir
        os.makedirs(outbox_dir, exist_ok=True)
        self._attempts = {}
        self._index_path = os.path.join(outbox_dir, "_sent_index.json")

    def _index(self):
        try:
            with open(self._index_path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    def send(self, *, sender, recipient, subject, body, idempotency_key):
        idx = self._index()
        if idempotency_key in idx:  # already delivered - return the original id
            return idx[idempotency_key]
        n = self._attempts[idempotency_key] = self._attempts.get(idempotency_key, 0) + 1
        if "+bounce@" in recipient:
            raise PermanentError("550 5.1.1 Recipient mailbox does not exist")
        if "+flaky@" in recipient and n <= 2:
            raise TransientError(f"421 4.7.0 Try again later (attempt {n})")

        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = sender, recipient, subject
        msg_id = f"<{uuid.uuid4()}@hitl.local>"
        msg["Message-ID"] = msg_id
        msg["X-Idempotency-Key"] = idempotency_key
        msg.set_content(body)
        path = os.path.join(self.dir, f"{int(time.time())}_{idempotency_key}.eml")
        with open(path, "wb") as f:
            f.write(bytes(msg))
        idx[idempotency_key] = msg_id
        with open(self._index_path, "w") as f:
            json.dump(idx, f)
        return msg_id


class SMTPSender:
    """Real SMTP delivery, enabled by setting SMTP_HOST."""
    name = "smtp"

    def __init__(self):
        self.host = os.environ["SMTP_HOST"]
        self.port = int(os.environ.get("SMTP_PORT", "587"))
        self.user = os.environ.get("SMTP_USER")
        self.password = os.environ.get("SMTP_PASSWORD")

    def send(self, *, sender, recipient, subject, body, idempotency_key):
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = os.environ.get("SMTP_FROM", sender), recipient, subject
        msg_id = f"<{idempotency_key}@hitl.local>"  # stable id lets receivers dedupe
        msg["Message-ID"] = msg_id
        msg.set_content(body)
        try:
            with smtplib.SMTP(self.host, self.port, timeout=30) as s:
                s.starttls()
                if self.user:
                    s.login(self.user, self.password)
                s.send_message(msg)
        except smtplib.SMTPRecipientsRefused as e:
            raise PermanentError(f"Recipient refused: {e}") from e
        except smtplib.SMTPAuthenticationError as e:
            raise PermanentError(f"SMTP auth failed: {e}") from e
        except smtplib.SMTPResponseException as e:
            err = TransientError if 400 <= e.smtp_code < 500 else PermanentError
            raise err(f"SMTP {e.smtp_code}: {e.smtp_error!r}") from e
        except (smtplib.SMTPException, OSError) as e:
            raise TransientError(f"SMTP connection error: {e}") from e
        return msg_id


def make_sender(outbox_dir):
    return SMTPSender() if os.environ.get("SMTP_HOST") else OutboxSender(outbox_dir)
