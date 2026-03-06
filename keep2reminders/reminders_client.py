"""Reminders access via JXA (JavaScript for Automation) through osascript.

Routes through Reminders.app rather than EventKit directly, which means:
  - No signed app bundle required
  - macOS shows the standard Automation permission dialog on first run
  - Trade-off: no push change notifications; we poll on the same interval as Keep
"""

import asyncio
import json
import logging
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

logger = logging.getLogger(__name__)


@dataclass
class ReminderItem:
    id: str           # Reminders persistent ID (x-apple-reminderkit://...)
    title: str
    completed: bool
    modified_at: datetime


def _jxa(script: str) -> str:
    """Run a JXA script via osascript and return stdout."""
    result = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", script],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


class RemindersClient:
    def __init__(self):
        self._authorized = False

    def request_access(self) -> bool:
        """Trigger Automation permission dialog by touching Reminders.app."""
        try:
            _jxa("Application('Reminders').lists().length")
            self._authorized = True
            logger.info("Reminders access granted")
            return True
        except RuntimeError as e:
            raise PermissionError(
                "Reminders access denied.\n"
                "Allow your terminal in:\n"
                "  System Settings → Privacy & Security → Automation → Reminders"
            ) from e

    def get_or_create_list(self, name: str) -> str:
        """Return the list name, creating the list if it doesn't exist."""
        script = f"""
        const app = Application('Reminders');
        const name = {json.dumps(name)};
        const existing = app.lists.whose({{name: name}});
        if (existing.length === 0) {{
            app.lists.push(app.List({{name: name}}));
        }}
        name
        """
        _jxa(script)
        logger.debug("Using Reminders list: %r", name)
        return name

    def get_reminders(self, list_name: str) -> list[ReminderItem]:
        """Fetch all reminders from a named list."""
        script = f"""
        const app = Application('Reminders');
        const list = app.lists.whose({{name: {json.dumps(list_name)}}})[0];
        JSON.stringify(list.reminders().map(r => ({{
            id: r.id(),
            name: r.name(),
            completed: r.completed(),
            modMs: r.modificationDate() ? r.modificationDate().getTime() : 0
        }})))
        """
        raw = _jxa(script)
        items = json.loads(raw)
        return [
            ReminderItem(
                id=item["id"],
                title=item["name"],
                completed=bool(item["completed"]),
                modified_at=datetime.fromtimestamp(item["modMs"] / 1000.0, tz=timezone.utc),
            )
            for item in items
        ]

    def add_reminder(self, list_name: str, title: str) -> str:
        """Create a new reminder. Returns its persistent ID."""
        results = self.add_reminders_bulk(list_name, [title])
        return results[0]

    def add_reminders_bulk(self, list_name: str, titles: list[str]) -> list[str]:
        """Create multiple reminders in a single JXA call. Returns list of IDs in same order."""
        if not titles:
            return []
        titles_json = json.dumps(titles)
        script = f"""
        const app = Application('Reminders');
        const list = app.lists.whose({{name: {json.dumps(list_name)}}})[0];
        const titles = {titles_json};
        const results = [];
        let known = new Set(list.reminders().map(r => r.id()));
        for (const title of titles) {{
            list.reminders.push(app.Reminder({{name: title}}));
            const allAfter = list.reminders().map(r => r.id());
            const newId = allAfter.find(id => !known.has(id));
            known.add(newId);
            results.push(newId);
        }}
        JSON.stringify(results)
        """
        raw = _jxa(script).strip()
        ids = json.loads(raw)
        for title, rid in zip(titles, ids):
            logger.debug("Created reminder %r → %s", title, rid)
        return ids

    def set_reminder_completed(self, reminder_id: str, completed: bool) -> None:
        script = f"""
        const app = Application('Reminders');
        for (const list of app.lists()) {{
            const m = list.reminders.whose({{id: {json.dumps(reminder_id)}}});
            if (m.length > 0) {{ m[0].completed = {'true' if completed else 'false'}; break; }}
        }}
        """
        _jxa(script)
        logger.debug("Set reminder %s completed=%s", reminder_id, completed)

    def update_reminder_title(self, reminder_id: str, title: str) -> None:
        script = f"""
        const app = Application('Reminders');
        for (const list of app.lists()) {{
            const m = list.reminders.whose({{id: {json.dumps(reminder_id)}}});
            if (m.length > 0) {{ m[0].name = {json.dumps(title)}; break; }}
        }}
        """
        _jxa(script)
        logger.debug("Updated reminder %s title=%r", reminder_id, title)

    def delete_reminder(self, reminder_id: str) -> None:
        script = f"""
        const app = Application('Reminders');
        for (const list of app.lists()) {{
            const m = list.reminders.whose({{id: {json.dumps(reminder_id)}}});
            if (m.length > 0) {{ app.delete(m[0]); break; }}
        }}
        """
        _jxa(script)
        logger.debug("Deleted reminder %s", reminder_id)

    def register_change_handler(self, callback: Callable, loop: asyncio.AbstractEventLoop) -> None:
        """No-op: change detection is done via polling in the main loop."""
        logger.debug("Reminders running in poll mode (JXA backend)")
