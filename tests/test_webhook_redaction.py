"""Webhook delivery failures must not log or store the webhook URL."""

import json
import logging

import requests

from observability import webhooks

MARKER = "dummy-marker-value"


def _fail(*a, **k):
    raise requests.exceptions.ConnectionError("Max retries exceeded with url: /hook/" + MARKER)


def _run(monkeypatch, tmp_path, sender):
    target = tmp_path / "logs" / "webhook_dead_letter.jsonl"
    real_join = webhooks.os.path.join

    def join(a, b, *rest):
        if b == "../logs/webhook_dead_letter.jsonl":
            return str(target)
        return real_join(a, b, *rest)

    monkeypatch.setattr(webhooks.os.path, "join", join)
    monkeypatch.setattr(webhooks.time, "sleep", lambda s: None)
    monkeypatch.setattr(webhooks.requests, "post", _fail)
    sender()
    return target


def test_discord_failure_logs_channel_and_type_only(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/api/webhooks/" + MARKER)
    with caplog.at_level(logging.ERROR):
        target = _run(monkeypatch, tmp_path, lambda: webhooks.WebhookManager.send_discord_notification("hello"))
    assert MARKER not in caplog.text
    assert "Discord" in caplog.text and "ConnectionError" in caplog.text
    record = json.loads(target.read_text().splitlines()[0])
    assert record["channel"] == "discord" and "url" not in record
    assert MARKER not in target.read_text()


def test_telegram_failure_logs_channel_and_type_only(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", MARKER)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    with caplog.at_level(logging.ERROR):
        target = _run(monkeypatch, tmp_path, lambda: webhooks.WebhookManager.send_telegram_notification("hello"))
    assert MARKER not in caplog.text
    assert "Telegram" in caplog.text and "ConnectionError" in caplog.text
    record = json.loads(target.read_text().splitlines()[0])
    assert record["channel"] == "telegram" and "url" not in record
    assert MARKER not in target.read_text()
