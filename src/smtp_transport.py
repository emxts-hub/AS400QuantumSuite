"""Shared SMTP connection setup for STARTTLS and implicit-TLS servers."""

from contextlib import contextmanager
import smtplib


@contextmanager
def smtp_connection(server, port, use_tls, timeout=15):
    if use_tls and port == 465:
        with smtplib.SMTP_SSL(server, port, timeout=timeout) as smtp:
            yield smtp
        return

    with smtplib.SMTP(server, port, timeout=timeout) as smtp:
        if use_tls:
            smtp.starttls()
        yield smtp
