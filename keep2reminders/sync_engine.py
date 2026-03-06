import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import SyncPair
from .keep_client import KeepClient, KeepItem
from .reminders_client import RemindersClient, ReminderItem

logger = logging.getLogger(__name__)


@dataclass
class PairSnapshot:
    """Last-known state for one sync pair, used to detect changes."""
    # keep_id -> KeepItem
    keep_items: dict[str, KeepItem] = field(default_factory=dict)
    # reminder_id -> ReminderItem
    reminder_items: dict[str, ReminderItem] = field(default_factory=dict)
    # keep_id -> reminder_id  (the join)
    keep_to_reminder: dict[str, str] = field(default_factory=dict)
    # reminder_id -> keep_id
    reminder_to_keep: dict[str, str] = field(default_factory=dict)


class SyncEngine:
    def __init__(
        self,
        keep_client: KeepClient,
        reminders_client: RemindersClient,
    ):
        self._keep = keep_client
        self._reminders = reminders_client
        # pair title -> PairSnapshot
        self._snapshots: dict[str, PairSnapshot] = {}
        # pair title -> list_name
        self._calendars: dict[str, object] = {}
        # pair title -> gkeepapi note
        self._notes: dict[str, object] = {}

    # ------------------------------------------------------------------ #
    #  Initial sync                                                        #
    # ------------------------------------------------------------------ #

    def initial_sync(self, pair: SyncPair) -> None:
        logger.info("Initial sync: Keep %r ↔ Reminders %r", pair.keep_note, pair.reminders_list)

        note = self._keep.get_note(pair.keep_note)
        if note is None:
            logger.warning("Keep note %r not found — skipping pair", pair.keep_note)
            return

        calendar = self._reminders.get_or_create_list(pair.reminders_list)
        self._calendars[pair.keep_note] = calendar
        self._notes[pair.keep_note] = note

        keep_items = self._keep.get_items(note)
        reminder_items = self._reminders.get_reminders(calendar)

        snap = PairSnapshot()

        # Index by name for matching
        reminders_by_name: dict[str, ReminderItem] = {ri.title: ri for ri in reminder_items}
        keep_by_name: dict[str, KeepItem] = {ki.text: ki for ki in keep_items}

        # 1. Match by name and reconcile; collect unmatched for bulk creation
        unmatched_keep: list[KeepItem] = []
        for ki in keep_items:
            if ki.text in reminders_by_name:
                ri = reminders_by_name[ki.text]
                snap.keep_items[ki.id] = ki
                snap.reminder_items[ri.id] = ri
                snap.keep_to_reminder[ki.id] = ri.id
                snap.reminder_to_keep[ri.id] = ki.id
                self._reconcile_matched(note, ki, ri)
                logger.debug("Matched by name: %r", ki.text)
            else:
                unmatched_keep.append(ki)

        # 2. Bulk-create all unmatched Keep items in Reminders (one JXA call)
        if unmatched_keep:
            new_rids = self._reminders.add_reminders_bulk(
                calendar, [ki.text for ki in unmatched_keep]
            )
            for ki, new_rid in zip(unmatched_keep, new_rids):
                if ki.checked:
                    self._reminders.set_reminder_completed(new_rid, True)
                new_ri = ReminderItem(
                    id=new_rid,
                    title=ki.text,
                    completed=ki.checked,
                    modified_at=datetime.now(tz=timezone.utc),
                )
                snap.keep_items[ki.id] = ki
                snap.reminder_items[new_rid] = new_ri
                snap.keep_to_reminder[ki.id] = new_rid
                snap.reminder_to_keep[new_rid] = ki.id
                logger.info("Keep→Reminders: added %r", ki.text)

        # 3. Reminders items with no matching Keep item → create in Keep
        unmatched_reminders = [ri for ri in reminder_items if ri.title not in keep_by_name]
        for ri in unmatched_reminders:
            if ri.id in snap.reminder_to_keep:
                continue  # already matched
            new_kid = self._keep.add_item(note, ri.title)
            if ri.completed:
                self._keep.set_item_checked(note, new_kid, True)
            new_ki = KeepItem(
                id=new_kid,
                text=ri.title,
                checked=ri.completed,
                modified_at=datetime.now(tz=timezone.utc),
            )
            snap.keep_items[new_kid] = new_ki
            snap.reminder_items[ri.id] = ri
            snap.keep_to_reminder[new_kid] = ri.id
            snap.reminder_to_keep[ri.id] = new_kid
            logger.info("Reminders→Keep: added %r", ri.title)

        self._snapshots[pair.keep_note] = snap

    def _reconcile_matched(self, note, ki: KeepItem, ri: ReminderItem) -> None:
        """For a matched pair, apply last-write-wins on checked/completed state."""
        if ki.checked == ri.completed:
            return  # in sync

        if ki.modified_at >= ri.modified_at:
            # Keep is newer
            self._reminders.set_reminder_completed(ri.id, ki.checked)
            logger.debug("Reconcile: Keep wins for %r (checked=%s)", ki.text, ki.checked)
        else:
            # Reminders is newer
            self._keep.set_item_checked(note, ki.id, ri.completed)
            logger.debug("Reconcile: Reminders wins for %r (completed=%s)", ri.title, ri.completed)

    # ------------------------------------------------------------------ #
    #  Keep poll handler                                                   #
    # ------------------------------------------------------------------ #

    def on_keep_polled(self, pair: SyncPair) -> None:
        """Diff Keep state against snapshot, push changes to Reminders."""
        snap = self._snapshots.get(pair.keep_note)
        note = self._notes.get(pair.keep_note)
        calendar = self._calendars.get(pair.keep_note)
        if snap is None or note is None or calendar is None:
            return

        current_keep = {ki.id: ki for ki in self._keep.get_items(note)}

        # Detect new or changed Keep items
        for kid, ki in current_keep.items():
            if kid not in snap.keep_items:
                # New item in Keep — create in Reminders
                new_rid = self._reminders.add_reminder(calendar, ki.text)
                if ki.checked:
                    self._reminders.set_reminder_completed(new_rid, True)
                new_ri = ReminderItem(
                    id=new_rid, title=ki.text, completed=ki.checked,
                    modified_at=datetime.now(tz=timezone.utc),
                )
                snap.keep_items[kid] = ki
                snap.reminder_items[new_rid] = new_ri
                snap.keep_to_reminder[kid] = new_rid
                snap.reminder_to_keep[new_rid] = kid
                logger.info("Keep poll: added %r to Reminders", ki.text)
            else:
                old_ki = snap.keep_items[kid]
                rid = snap.keep_to_reminder.get(kid)
                if rid is None:
                    continue
                if ki.text != old_ki.text:
                    self._reminders.update_reminder_title(rid, ki.text)
                    logger.info("Keep poll: updated title %r → %r", old_ki.text, ki.text)
                if ki.checked != old_ki.checked:
                    self._reminders.set_reminder_completed(rid, ki.checked)
                    logger.info("Keep poll: checked=%s for %r", ki.checked, ki.text)
                snap.keep_items[kid] = ki
                if rid in snap.reminder_items:
                    snap.reminder_items[rid] = ReminderItem(
                        id=rid, title=ki.text, completed=ki.checked,
                        modified_at=datetime.now(tz=timezone.utc),
                    )

        # Detect deleted Keep items
        deleted_kids = set(snap.keep_items) - set(current_keep)
        for kid in deleted_kids:
            rid = snap.keep_to_reminder.pop(kid, None)
            snap.keep_items.pop(kid, None)
            if rid:
                self._reminders.delete_reminder(rid)
                snap.reminder_items.pop(rid, None)
                snap.reminder_to_keep.pop(rid, None)
                logger.info("Keep poll: deleted reminder for keep_id=%s", kid)

    # ------------------------------------------------------------------ #
    #  Reminders change handler                                            #
    # ------------------------------------------------------------------ #

    def on_reminders_changed(self, pair: SyncPair) -> None:
        """Diff Reminders state against snapshot, push changes to Keep."""
        snap = self._snapshots.get(pair.keep_note)
        note = self._notes.get(pair.keep_note)
        calendar = self._calendars.get(pair.keep_note)
        if snap is None or note is None or calendar is None:
            return

        current_reminders = {ri.id: ri for ri in self._reminders.get_reminders(calendar)}

        # Detect new or changed Reminders
        for rid, ri in current_reminders.items():
            if rid not in snap.reminder_items:
                # Truly new reminder from user — create in Keep
                new_kid = self._keep.add_item(note, ri.title)
                if ri.completed:
                    self._keep.set_item_checked(note, new_kid, True)
                new_ki = KeepItem(
                    id=new_kid, text=ri.title, checked=ri.completed,
                    modified_at=datetime.now(tz=timezone.utc),
                )
                snap.keep_items[new_kid] = new_ki
                snap.reminder_items[rid] = ri
                snap.keep_to_reminder[new_kid] = rid
                snap.reminder_to_keep[rid] = new_kid
                logger.info("Reminders change: added %r to Keep", ri.title)
            else:
                old_ri = snap.reminder_items[rid]
                kid = snap.reminder_to_keep.get(rid)
                if kid is None:
                    continue
                if ri.title != old_ri.title:
                    self._keep.set_item_text(note, kid, ri.title)
                    logger.info("Reminders change: updated title %r → %r", old_ri.title, ri.title)
                if ri.completed != old_ri.completed:
                    self._keep.set_item_checked(note, kid, ri.completed)
                    logger.info(
                        "Reminders change: completed=%s for %r", ri.completed, ri.title
                    )
                snap.reminder_items[rid] = ri
                if kid in snap.keep_items:
                    snap.keep_items[kid] = KeepItem(
                        id=kid, text=ri.title, checked=ri.completed,
                        modified_at=datetime.now(tz=timezone.utc),
                    )

        # Detect deleted Reminders
        deleted_rids = set(snap.reminder_items) - set(current_reminders)
        for rid in deleted_rids:
            kid = snap.reminder_to_keep.pop(rid, None)
            snap.reminder_items.pop(rid, None)
            if kid:
                self._keep.delete_item(note, kid)
                snap.keep_items.pop(kid, None)
                snap.keep_to_reminder.pop(kid, None)
                logger.info("Reminders change: deleted Keep item keep_id=%s", kid)
