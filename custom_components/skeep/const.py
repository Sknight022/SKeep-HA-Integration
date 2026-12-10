"""Constants for the SKeep integration."""

from __future__ import annotations

DOMAIN = "skeep"
VERSION = "0.2.0"

CONF_URL = "url"
CONF_TOKEN = "token"
CONF_TODO_LISTS = "todo_lists"
CONF_AI_ENTITY = "ai_task_entity"
CONF_ANSWER_AI = "answer_ai"

DEFAULT_AI_ENTITY = "ai_task.google_ai_task"

STORAGE_VERSION = 1

# Dispatcher signal: the connection to SKeep went up or down (entry_id is appended).
SIGNAL_CONNECTION = f"{DOMAIN}_connection_"

SERVICE_CREATE_NOTE = "create_note"
SERVICE_CREATE_REMINDER = "create_reminder"
SERVICE_COMPLETE_REMINDER = "complete_reminder"
SERVICE_SNOOZE_REMINDER = "snooze_reminder"
