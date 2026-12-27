# Changelog

## 2.0.0

HumanRail is now a self-contained server. It no longer uses the hosted HumanRail API.

- Added `humanrail serve`, with the tools `ask_human`, `get_answer`, `cancel_question` and `recent_questions`.
- Added an answer page that works on a phone, and notifications to the terminal, Slack, Discord and ntfy.
- Removed the 1.x tools (`create_task`, `get_task`, `wait_for_task`, `cancel_task`, `list_tasks`, `get_usage`, `health_check`) and the settings `HUMANRAIL_API_KEY` and `HUMANRAIL_BASE_URL`.
- Requires Python 3.11 or newer.

## 1.0.0

A client for the hosted HumanRail marketplace, now closed to new signups.
