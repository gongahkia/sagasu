"""Reconciling an amendment whose booking FBS replaced with a new reference.

Seen live on 23 Nov 2026: a saved FBS edit cancels the booking and saves a new
one under a new reference number. So an amendment with an uncertain outcome is
proven by the old reference showing Cancelled and exactly one live booking in
the amended room and time whose details match the private digest.

Everything here is a stand-in: listings and booking details are mocks, the
journal is a temporary file. Nothing reaches FBS or Microsoft.
"""

import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from sagasu.action_journal import (
    RESULT_KEYS,
    ActionJournal,
    JournalError,
    action_summary,
)
from sagasu.amendments import matches_digest, observed_values, prepare_amendment
from sagasu.booking_details import BookingDetailsUnavailable
from sagasu.mcp_service import AgentService, Job
from sagasu.reconciliation import reconcile, replacement_rows

KEY = b"k" * 32
OTHER_KEY = b"x" * 32
# The live shape: the edit cancelled ...793 and saved ...800 in the same slot.
OLD = "BK-20991123-000793"
NEW = "BK-20991123-000800"
OTHER = "BK-20991123-000801"
ROOM = "SCIS1 GSR 2-1"
DATE, START, END = "30-Nov-2099", "08:30", "09:00"
SLOT = "30-Nov-2099 (Mon) 08:30 - 09:00 (0.5hrs)"
OLD_PURPOSE = "Original purpose"
NEW_PURPOSE = "Changed purpose"
CURRENT = {
    "reference_number": OLD,
    "room": ROOM,
    "date": DATE,
    "start_time": START,
    "end_time": END,
    "purpose": OLD_PURPOSE,
    "usage_type": "AdHoc",
    "booking_usage": "Meeting",
    "participants": ["FRIEND"],
    "building": "School of Computing & Information Systems 1",
    "facility_type": "Group Study Room",
    "fbs_status": "Confirmed",
}
NOT_LIVE = (
    "Cancelled",
    "Canceled",
    "Rejected",
    "Withdrawn",
    "Expired",
    "Not Confirmed",
    "Unconfirmed",
)


def options():
    return {
        "available": True,
        "current": copy.deepcopy(CURRENT),
        "supported_changes": [
            "date",
            "start_time",
            "end_time",
            "purpose",
            "usage_type",
            "booking_usage",
        ],
        "usage_types": ["AdHoc", "Academic"],
        "booking_usages": ["Meeting", "Research"],
    }


def amend_summary(changes=None, key=KEY):
    """What the service stores for an amend: the TARGET fields plus a digest."""
    return action_summary(
        "amend", prepare_amendment(options(), changes or {"purpose": NEW_PURPOSE}, key)
    )


def payload(summary=None, **extra):
    """What reconcile_operation sends for an amend."""
    data = {
        "operation_id": "op-amend",
        "kind": "amend",
        "summary": copy.deepcopy(amend_summary() if summary is None else summary),
        "reference_number": OLD,
        "verification_key": KEY,
        # reconcile_operation sends this for an outcome_unknown amend.
        "submitted": True,
    }
    data.update(extra)
    return data


def row(reference, status="Confirmed", *, room=ROOM, when=SLOT):
    return {
        "reference_number": reference,
        "date_time": when,
        "room": room,
        "fbs_status": status,
        "can_cancel": status.strip().casefold() == "confirmed",
    }


def listing(rows, complete=True):
    return {
        "bookings": copy.deepcopy(rows),
        "total": len(rows) if complete else len(rows) + 50,
        "complete": complete,
    }


def details(reference, **changed):
    """A verified detail view of the booking as the amendment left it."""
    data = {
        "reference_verified": True,
        "reference_number": reference,
        "room": ROOM,
        "date": DATE,
        "start_time": START,
        "end_time": END,
        "purpose": NEW_PURPOSE,
        "fbs_status": "Confirmed",
        "additional_details": {"use_type": "AdHoc", "booking_usage": "Meeting"},
        "source": "my_bookings",
    }
    data.update(changed)
    return data


def stand_in(rows, found=None, complete=True):
    """Patches for the two reads reconcile() makes; returns (patches, reader)."""
    found = {} if found is None else found

    async def lookup(client, reference, **options):
        if reference not in found:
            raise BookingDetailsUnavailable("not in the stand-in listing")
        return copy.deepcopy(found[reference])

    reader = AsyncMock(side_effect=lookup)
    patches = (
        patch(
            "sagasu.reconciliation.read_bookings",
            AsyncMock(return_value=listing(rows, complete)),
        ),
        patch("sagasu.booking_details.read_booking_details", reader),
    )
    return patches, reader


async def run(data, rows, found=None, *, complete=True):
    """reconcile() against stand-in reads; the client is never touched."""
    (bookings, reading), reader = stand_in(rows, found, complete)
    with bookings, reading:
        result = await reconcile(Mock(), data)
    return result, reader


class Case(unittest.IsolatedAsyncioTestCase):
    def assertAmended(self, result, reference=NEW, status="Confirmed"):
        self.assertEqual(result["state"], "amended", result)
        self.assertIs(result["action_outcome_verified"], True)
        self.assertIs(result["safe_to_retry"], False)
        self.assertEqual(result["reference_number"], reference)
        self.assertEqual(result["fbs_status"], status)

    def assertUnresolved(self, result, status="Cancelled"):
        self.assertEqual(result["state"], "unresolved", result)
        self.assertIs(result["action_outcome_verified"], False)
        self.assertIs(result["safe_to_retry"], False)
        # Never the candidate's reference or status: nothing was attributed.
        self.assertEqual(result["reference_number"], OLD)
        self.assertEqual(result["fbs_status"], status)


class SummaryShapeTests(unittest.TestCase):
    def test_amend_summary_holds_the_target_slot_and_no_purpose_text(self):
        summary = amend_summary()
        self.assertEqual(summary["reference_number"], OLD)
        self.assertEqual(summary["room"], ROOM)
        self.assertEqual(
            (summary["date"], summary["start_time"], summary["end_time"]),
            (DATE, START, END),
        )
        self.assertEqual(summary["verification_fields"], "purpose")
        self.assertRegex(summary["verification_digest"], r"^[a-f0-9]{64}$")
        self.assertNotIn(NEW_PURPOSE, json.dumps(summary))
        self.assertNotIn(OLD_PURPOSE, json.dumps(summary))

    def test_the_stand_in_details_match_the_digest_only_with_the_right_key(self):
        summary = amend_summary()
        self.assertTrue(matches_digest(KEY, summary, observed_values(details(NEW))))
        self.assertFalse(
            matches_digest(OTHER_KEY, summary, observed_values(details(NEW)))
        )
        self.assertFalse(
            matches_digest(
                KEY, summary, observed_values(details(NEW, purpose=OLD_PURPOSE))
            )
        )


class ReplacementFollowedTests(Case):
    async def test_cancelled_reference_with_one_confirmed_replacement_is_amended(self):
        result, reader = await run(
            payload(), [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        self.assertAmended(result)
        self.assertIs(result["source_complete"], True)
        # Only the replacement's own detail view is opened, from My Bookings.
        reader.assert_awaited_once()
        self.assertEqual(reader.await_args.args[1], NEW)
        self.assertEqual(
            reader.await_args.kwargs, {"source": "bookings", "include_additional": True}
        )

    async def test_pending_confirmation_replacement_is_amended(self):
        result, _ = await run(
            payload(),
            [row(OLD, "Cancelled"), row(NEW, "Pending Confirmation")],
            {NEW: details(NEW, fbs_status="Pending Confirmation")},
        )
        self.assertAmended(result, status="Pending Confirmation")

    async def test_cancelled_is_recognised_in_either_spelling_and_any_case(self):
        for spelling in (
            "Cancelled",
            "Canceled",
            "CANCELLED",
            " canceled ",
            "cancelled",
        ):
            with self.subTest(spelling=spelling):
                result, _ = await run(
                    payload(), [row(OLD, spelling), row(NEW)], {NEW: details(NEW)}
                )
                self.assertAmended(result)

    async def test_live_status_ignores_case_and_surrounding_space(self):
        for status in (" confirmed ", "CONFIRMED", "pending confirmation"):
            with self.subTest(status=status):
                result, _ = await run(
                    payload(),
                    [row(OLD, "Cancelled"), row(NEW, status)],
                    {NEW: details(NEW)},
                )
                # The status is reported as FBS wrote it.
                self.assertAmended(result, status=status)

    async def test_row_order_and_unrelated_rows_do_not_matter(self):
        rows = [
            row("BK-20991123-000001", room="SCIS1 GSR 2-2"),
            row(NEW),
            row("BK-20991123-000002", when="30-Nov-2099 (Mon) 09:00 - 09:30 (0.5hrs)"),
            # Earlier dead bookings in the very same slot are not candidates.
            row("BK-20991123-000003", "Cancelled"),
            row("BK-20991123-000004", "Rejected"),
            row(OLD, "Cancelled"),
            row("BK-20991123-000005", when="01-Dec-2099 (Tue) 08:30 - 09:00 (0.5hrs)"),
        ]
        result, reader = await run(payload(), rows, {NEW: details(NEW)})
        self.assertAmended(result)
        self.assertEqual(reader.await_args.args[1], NEW)

    async def test_listing_date_time_is_read_in_the_shapes_fbs_writes(self):
        for when in (
            "30-Nov-2099 08:30-09:00",
            "30-Nov-2099 08:30 - 09:00",
            "30-Nov-2099 (Mon) 08:30 - 09:00 (0.5hrs)",
        ):
            with self.subTest(when=when):
                result, _ = await run(
                    payload(),
                    [row(OLD, "Cancelled", when=when), row(NEW, when=when)],
                    {NEW: details(NEW)},
                )
                self.assertAmended(result)

    async def test_classification_change_is_followed_by_its_digest(self):
        summary = amend_summary({"booking_usage": "Research"})
        self.assertEqual(summary["verification_fields"], "booking_usage")
        rows = [row(OLD, "Cancelled"), row(NEW)]
        matching = details(
            NEW,
            purpose=OLD_PURPOSE,
            additional_details={"use_type": "AdHoc", "booking_usage": "Research"},
        )
        result, _ = await run(payload(summary), rows, {NEW: matching})
        self.assertAmended(result)
        unchanged = details(NEW, purpose=OLD_PURPOSE)
        result, _ = await run(payload(summary), rows, {NEW: unchanged})
        self.assertUnresolved(result)


class ReplacementNotFollowedTests(Case):
    async def test_no_replacement_is_unresolved_and_opens_no_detail_view(self):
        result, reader = await run(payload(), [row(OLD, "Cancelled")], {})
        self.assertUnresolved(result)
        self.assertIs(result["source_complete"], True)
        reader.assert_not_awaited()

    async def test_two_replacements_are_unresolved_even_if_one_matches(self):
        for second in ("Confirmed", "Pending Confirmation"):
            with self.subTest(second=second):
                result, reader = await run(
                    payload(),
                    [row(OLD, "Cancelled"), row(NEW), row(OTHER, second)],
                    # Only NEW carries the amended purpose; it is still not chosen.
                    {NEW: details(NEW), OTHER: details(OTHER, purpose=OLD_PURPOSE)},
                )
                self.assertUnresolved(result)
                reader.assert_not_awaited()

    async def test_incomplete_listing_is_unresolved(self):
        result, reader = await run(
            payload(),
            [row(OLD, "Cancelled"), row(NEW)],
            {NEW: details(NEW)},
            complete=False,
        )
        self.assertUnresolved(result)
        self.assertIs(result["source_complete"], False)
        reader.assert_not_awaited()

    async def test_completeness_must_be_exactly_true(self):
        for complete in (1, "true", None):
            with self.subTest(complete=complete):
                (bookings, reading), reader = stand_in([], {NEW: details(NEW)})
                page = listing([row(OLD, "Cancelled"), row(NEW)])
                page["complete"] = complete
                with (
                    patch(
                        "sagasu.reconciliation.read_bookings",
                        AsyncMock(return_value=page),
                    ),
                    reading,
                ):
                    result = await reconcile(Mock(), payload())
                self.assertUnresolved(result)
                reader.assert_not_awaited()

    async def test_booking_in_another_room_or_time_is_not_a_replacement(self):
        elsewhere = {
            "another room": row(NEW, room="SCIS1 GSR 2-2"),
            "room name with a suffix": row(NEW, room=ROOM + "0"),
            "another date": row(NEW, when="01-Dec-2099 (Tue) 08:30 - 09:00 (0.5hrs)"),
            "another start": row(NEW, when="30-Nov-2099 (Mon) 08:00 - 09:00 (1hrs)"),
            "another end": row(NEW, when="30-Nov-2099 (Mon) 08:30 - 09:30 (1hrs)"),
            "later slot": row(NEW, when="30-Nov-2099 (Mon) 09:00 - 09:30 (0.5hrs)"),
        }
        for name, candidate in elsewhere.items():
            with self.subTest(name):
                result, reader = await run(
                    payload(),
                    [row(OLD, "Cancelled"), candidate],
                    # Even if its detail view would match the digest.
                    {NEW: details(NEW)},
                )
                self.assertUnresolved(result)
                reader.assert_not_awaited()

    async def test_replacement_that_is_not_live_is_not_followed(self):
        for status in NOT_LIVE:
            with self.subTest(status=status):
                result, reader = await run(
                    payload(),
                    [row(OLD, "Cancelled"), row(NEW, status)],
                    {NEW: details(NEW, fbs_status=status)},
                )
                self.assertUnresolved(result)
                reader.assert_not_awaited()

    async def test_replacement_whose_details_do_not_match_the_digest_is_unresolved(
        self,
    ):
        for name, purpose in (
            ("purpose never changed", OLD_PURPOSE),
            ("another purpose", "Someone else's meeting"),
            ("longer purpose", NEW_PURPOSE + " and more"),
            ("purpose in another case", NEW_PURPOSE.upper()),
            ("no purpose shown", None),
        ):
            with self.subTest(name):
                result, reader = await run(
                    payload(),
                    [row(OLD, "Cancelled"), row(NEW)],
                    {NEW: details(NEW, purpose=purpose)},
                )
                self.assertUnresolved(result)
                reader.assert_awaited_once()

    async def test_details_for_another_or_unverified_reference_are_unresolved(self):
        cases = {
            "another reference": details(OTHER),
            "the old reference": details(OLD),
            "no reference": details(None),
            "reference not verified": details(NEW, reference_verified=False),
            "verification truthy, not True": details(NEW, reference_verified="true"),
            "verification 1": details(NEW, reference_verified=1),
            "another room": details(NEW, room="SCIS1 GSR 2-2"),
            "another date": details(NEW, date="01-Dec-2099"),
            "another start": details(NEW, start_time="08:00"),
            "another end": details(NEW, end_time="09:30"),
            "nothing readable": {"reference_verified": False},
        }
        missing = details(NEW)
        del missing["reference_verified"]
        cases["verification missing"] = missing
        for name, shown in cases.items():
            with self.subTest(name):
                result, _ = await run(
                    payload(), [row(OLD, "Cancelled"), row(NEW)], {NEW: shown}
                )
                self.assertUnresolved(result)

    async def test_missing_or_wrong_verification_key_is_unresolved(self):
        rows, found = [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        without = payload()
        del without["verification_key"]
        result, _ = await run(without, rows, found)
        self.assertUnresolved(result)
        for name, key in (
            ("None", None),
            ("text", "k" * 32),
            ("hex text", KEY.hex()),
            ("bytearray", bytearray(KEY)),
            ("another key", OTHER_KEY),
        ):
            with self.subTest(name):
                result, _ = await run(payload(verification_key=key), rows, found)
                self.assertUnresolved(result)

    async def test_broken_digest_metadata_is_unresolved(self):
        good = amend_summary()
        cases = {
            "digest not hex": {**good, "verification_digest": "invalid"},
            "digest of another change": {
                **good,
                "verification_digest": amend_summary({"purpose": "Other"})[
                    "verification_digest"
                ],
            },
            "digest made with another key": amend_summary(key=OTHER_KEY),
            "unknown field": {**good, "verification_fields": "room"},
            "fields empty": {**good, "verification_fields": ""},
            "no digest": {k: v for k, v in good.items() if k != "verification_digest"},
            "no fields": {k: v for k, v in good.items() if k != "verification_fields"},
        }
        for name, summary in cases.items():
            with self.subTest(name):
                result, _ = await run(
                    payload(summary),
                    [row(OLD, "Cancelled"), row(NEW)],
                    {NEW: details(NEW)},
                )
                self.assertUnresolved(result)

    async def test_summary_without_the_slot_finds_no_replacement(self):
        good = amend_summary()
        for missing in ("room", "date", "start_time", "end_time"):
            with self.subTest(missing=missing):
                summary = {k: v for k, v in good.items() if k != missing}
                result, reader = await run(
                    payload(summary),
                    [row(OLD, "Cancelled"), row(NEW)],
                    {NEW: details(NEW)},
                )
                self.assertUnresolved(result)
                reader.assert_not_awaited()

    async def test_unreadable_replacement_never_counts_as_amended(self):
        # The candidate's detail view cannot be opened: the error may surface
        # or the result may be unresolved, but nothing is verified.
        try:
            result, _ = await run(payload(), [row(OLD, "Cancelled"), row(NEW)], {})
        except BookingDetailsUnavailable:
            return
        self.assertUnresolved(result)


class OriginalReferenceStillLiveTests(Case):
    """The earlier behaviour: an edit FBS kept under the same reference."""

    async def test_own_details_matching_is_amended_under_the_same_reference(self):
        for status in ("Confirmed", "Pending Confirmation"):
            with self.subTest(status=status):
                result, reader = await run(
                    payload(), [row(OLD, status)], {OLD: details(OLD)}
                )
                self.assertAmended(result, reference=OLD, status=status)
                reader.assert_awaited_once()
                self.assertEqual(reader.await_args.args[1], OLD)

    async def test_own_details_not_matching_is_unresolved(self):
        for name, shown in (
            ("purpose unchanged", details(OLD, purpose=OLD_PURPOSE)),
            ("another reference", details(NEW)),
            ("not verified", details(OLD, reference_verified=False)),
            ("another room", details(OLD, room="SCIS1 GSR 2-2")),
            ("another end", details(OLD, end_time="09:30")),
        ):
            with self.subTest(name):
                result, _ = await run(payload(), [row(OLD)], {OLD: shown})
                self.assertUnresolved(result, status="Confirmed")

    async def test_live_reference_is_never_swapped_for_a_lookalike(self):
        # The old reference is still Confirmed and unchanged. Another live
        # booking in the same slot carries the amended purpose: not ours.
        result, reader = await run(
            payload(),
            [row(OLD), row(NEW)],
            {OLD: details(OLD, purpose=OLD_PURPOSE), NEW: details(NEW)},
        )
        self.assertUnresolved(result, status="Confirmed")
        reader.assert_awaited_once()
        self.assertEqual(reader.await_args.args[1], OLD)

    async def test_only_cancelled_starts_the_search_for_a_replacement(self):
        for status in ("Rejected", "Withdrawn", "Expired", "Cancelled by Admin"):
            with self.subTest(status=status):
                result, reader = await run(
                    payload(),
                    [row(OLD, status), row(NEW)],
                    {OLD: details(OLD, fbs_status=status), NEW: details(NEW)},
                )
                self.assertUnresolved(result, status=status)
                self.assertNotEqual(reader.await_args.args[1], NEW)

    async def test_missing_reference_is_not_found_even_with_a_lookalike(self):
        # Without the old reference in the listing there is no proof that FBS
        # cancelled it, so a matching booking in the slot proves nothing.
        result, reader = await run(payload(), [row(NEW)], {NEW: details(NEW)})
        self.assertEqual(result["state"], "not_found")
        self.assertIs(result["action_outcome_verified"], False)
        self.assertIs(result["safe_to_retry"], False)
        self.assertEqual(result["reference_number"], OLD)
        reader.assert_not_awaited()

    async def test_reference_listed_twice_is_ambiguous(self):
        result, reader = await run(
            payload(),
            [row(OLD, "Cancelled"), row(OLD, "Cancelled"), row(NEW)],
            {NEW: details(NEW)},
        )
        self.assertEqual(result["state"], "ambiguous")
        self.assertIs(result["action_outcome_verified"], False)
        self.assertNotEqual(result["reference_number"], NEW)
        reader.assert_not_awaited()

    async def test_known_new_reference_is_checked_directly(self):
        # After a verified amendment the journal result names the NEW
        # reference; the summary still names the one that was reviewed.
        data = payload(reference_number=NEW)
        self.assertEqual(data["summary"]["reference_number"], OLD)
        result, reader = await run(
            data, [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        self.assertAmended(result)
        self.assertEqual(reader.await_args.args[1], NEW)

    async def test_summary_reference_is_used_when_the_payload_has_none(self):
        data = payload(reference_number=None)
        result, _ = await run(
            data, [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        self.assertAmended(result)


class MovedSlotTests(Case):
    """The summary holds the TARGET date and time, so that slot is searched."""

    MOVED = {"date": "01-Dec-2099", "start_time": "10:00", "end_time": "11:00"}
    MOVED_SLOT = "01-Dec-2099 (Tue) 10:00 - 11:00 (1hrs)"

    def moved_details(self, reference=NEW, **changed):
        return details(reference, purpose=OLD_PURPOSE, **{**self.MOVED, **changed})

    async def test_summary_names_the_new_slot(self):
        summary = amend_summary(self.MOVED)
        self.assertEqual(
            (summary["date"], summary["start_time"], summary["end_time"]),
            ("01-Dec-2099", "10:00", "11:00"),
        )
        self.assertEqual(summary["verification_fields"], "date,end_time,start_time")
        self.assertEqual(summary["reference_number"], OLD)

    async def test_replacement_is_found_at_the_new_slot(self):
        result, reader = await run(
            payload(amend_summary(self.MOVED)),
            # FBS lists the cancelled original in its old slot.
            [row(OLD, "Cancelled"), row(NEW, when=self.MOVED_SLOT)],
            {NEW: self.moved_details()},
        )
        self.assertAmended(result)
        self.assertEqual(reader.await_args.args[1], NEW)

    async def test_booking_left_in_the_old_slot_is_not_the_replacement(self):
        result, reader = await run(
            payload(amend_summary(self.MOVED)),
            [row(OLD, "Cancelled"), row(NEW)],
            {NEW: details(NEW, purpose=OLD_PURPOSE)},
        )
        self.assertUnresolved(result)
        reader.assert_not_awaited()

    async def test_old_slot_booking_does_not_hide_or_double_the_new_slot_one(self):
        result, reader = await run(
            payload(amend_summary(self.MOVED)),
            [row(OLD, "Cancelled"), row(OTHER), row(NEW, when=self.MOVED_SLOT)],
            {NEW: self.moved_details(), OTHER: details(OTHER)},
        )
        self.assertAmended(result)
        self.assertEqual(reader.await_args.args[1], NEW)

    async def test_details_must_show_the_new_slot_too(self):
        for name, changed in (
            ("old date", {"date": DATE}),
            ("old start", {"start_time": START}),
            ("old end", {"end_time": END}),
        ):
            with self.subTest(name):
                result, _ = await run(
                    payload(amend_summary(self.MOVED)),
                    [row(OLD, "Cancelled"), row(NEW, when=self.MOVED_SLOT)],
                    {NEW: self.moved_details(**changed)},
                )
                self.assertUnresolved(result)

    async def test_longer_booking_is_found_by_its_new_end(self):
        summary = amend_summary({"end_time": "10:00"})
        self.assertEqual(summary["verification_fields"], "end_time")
        longer = "30-Nov-2099 (Mon) 08:30 - 10:00 (1.5hrs)"
        result, _ = await run(
            payload(summary),
            [row(OLD, "Cancelled"), row(NEW, when=longer)],
            {NEW: details(NEW, purpose=OLD_PURPOSE, end_time="10:00")},
        )
        self.assertAmended(result)
        # A live booking that still ends at the old time is not it.
        result, reader = await run(
            payload(summary),
            [row(OLD, "Cancelled"), row(NEW)],
            {NEW: details(NEW, purpose=OLD_PURPOSE)},
        )
        self.assertUnresolved(result)
        reader.assert_not_awaited()

    async def test_original_reference_kept_and_moved_is_still_amended(self):
        result, _ = await run(
            payload(amend_summary(self.MOVED)),
            [row(OLD, when=self.MOVED_SLOT)],
            {OLD: self.moved_details(OLD)},
        )
        self.assertAmended(result, reference=OLD)


class UnreadableRowTests(Case):
    GARBLED = ("", "soon", "30/11/2099 08:30-09:00", "30-Nov-2099", "08:30 - 09:00")

    async def test_row_with_unparseable_date_time_is_skipped_not_fatal(self):
        for when in self.GARBLED:
            with self.subTest(when=when):
                result, reader = await run(
                    payload(),
                    [row(OLD, "Cancelled"), row(OTHER, when=when), row(NEW)],
                    {NEW: details(NEW), OTHER: details(OTHER)},
                )
                self.assertAmended(result)
                self.assertEqual(reader.await_args.args[1], NEW)

    async def test_unparseable_row_alone_is_not_a_replacement(self):
        for when in self.GARBLED:
            with self.subTest(when=when):
                result, reader = await run(
                    payload(),
                    [row(OLD, "Cancelled"), row(NEW, when=when)],
                    {NEW: details(NEW)},
                )
                self.assertUnresolved(result)
                reader.assert_not_awaited()

    async def test_cancelled_original_with_unparseable_date_time_is_followed(self):
        # The original's own row is matched by reference, never parsed.
        result, _ = await run(
            payload(),
            [row(OLD, "Cancelled", when="unreadable"), row(NEW)],
            {NEW: details(NEW)},
        )
        self.assertAmended(result)


class ReplacementRowsTests(unittest.TestCase):
    def rows(self, rows, summary=None, reference=OLD):
        return replacement_rows(
            listing(rows), reference, amend_summary() if summary is None else summary
        )

    def test_returns_the_live_rows_in_the_amended_room_and_time(self):
        confirmed, pending = row(NEW), row(OTHER, "Pending Confirmation")
        found = self.rows([row(OLD, "Cancelled"), confirmed, pending])
        self.assertEqual(found, [confirmed, pending])

    def test_the_reference_itself_is_never_its_own_replacement(self):
        # Even if a stale listing still showed it live.
        self.assertEqual(self.rows([row(OLD), row(OLD, "Pending Confirmation")]), [])
        self.assertEqual(self.rows([row(OLD), row(NEW)]), [row(NEW)])
        self.assertEqual(self.rows([row(OLD), row(NEW)], reference=NEW), [row(OLD)])

    def test_dead_rows_other_rooms_and_other_times_are_left_out(self):
        rows = [row(NEW, status) for status in NOT_LIVE]
        rows += [
            row(NEW, room="SCIS1 GSR 2-2"),
            row(NEW, when="30-Nov-2099 (Mon) 09:00 - 09:30 (0.5hrs)"),
            row(NEW, when="29-Nov-2099 (Sun) 08:30 - 09:00 (0.5hrs)"),
        ]
        self.assertEqual(self.rows(rows), [])

    def test_unparseable_rows_are_skipped(self):
        self.assertEqual(
            self.rows([row("BK-20991123-000009", when="garbled"), row(NEW)]),
            [row(NEW)],
        )
        self.assertEqual(self.rows([row(NEW, when="garbled")]), [])

    def test_room_and_status_ignore_case_and_surrounding_space(self):
        spaced = row(NEW, " CONFIRMED ", room="  scis1 gsr 2-1 ")
        self.assertEqual(self.rows([spaced]), [spaced])

    def test_summary_without_a_full_slot_matches_nothing(self):
        good = amend_summary()
        for missing in ("room", "date", "start_time", "end_time"):
            with self.subTest(missing=missing):
                summary = {k: v for k, v in good.items() if k != missing}
                self.assertEqual(self.rows([row(NEW)], summary), [])
        self.assertEqual(self.rows([row(NEW)], {**good, "room": ""}), [])
        self.assertEqual(self.rows([row(NEW)], {**good, "date": None}), [])

    def test_empty_listing(self):
        self.assertEqual(self.rows([]), [])


class WrongAttributionTests(Case):
    """Evidence that belongs to another booking must not verify the amendment."""

    async def test_lookalike_row_whose_details_are_another_booking(self):
        # The listing row sits in the right slot, but its detail view is of a
        # booking in another room or under another reference.
        for name, shown in (
            ("another room", details(NEW, room="SCIS1 GSR 2-2")),
            ("another reference", details(OTHER)),
            ("another day", details(NEW, date="01-Dec-2099")),
        ):
            with self.subTest(name):
                result, _ = await run(
                    payload(), [row(OLD, "Cancelled"), row(NEW)], {NEW: shown}
                )
                self.assertUnresolved(result)

    async def test_someone_elses_booking_of_the_freed_slot_does_not_match(self):
        # The amendment never saved; the booking was cancelled by hand and the
        # room was booked again for the same time with its own purpose.
        result, _ = await run(
            payload(),
            [row(OLD, "Cancelled"), row(NEW)],
            {NEW: details(NEW, purpose="Team sync")},
        )
        self.assertUnresolved(result)

    async def test_digest_of_another_amendment_does_not_verify_this_one(self):
        # Two amendments of the same booking asked for different purposes.
        # The replacement carries the other one's text.
        other = amend_summary({"purpose": "Another amendment"})
        rows = [row(OLD, "Cancelled"), row(NEW)]
        found = {NEW: details(NEW, purpose="Another amendment")}
        result, _ = await run(payload(), rows, found)
        self.assertUnresolved(result)
        result, _ = await run(payload(other), rows, found)
        self.assertAmended(result)

    async def test_same_slot_in_a_room_with_a_similar_name_is_not_followed(self):
        for room in ("SCIS1 GSR 2-10", "SCIS1 GSR 2-", "SCIS2 GSR 2-1", "GSR 2-1"):
            with self.subTest(room=room):
                result, reader = await run(
                    payload(),
                    [row(OLD, "Cancelled"), row(NEW, room=room)],
                    {NEW: details(NEW, room=room)},
                )
                self.assertUnresolved(result)
                reader.assert_not_awaited()

    async def test_replacement_being_cancelled_is_reported_with_its_true_status(self):
        # "Pending Cancellation" starts with "pending". Whether or not such a
        # row is followed, the answer must not hide that it is being cancelled.
        status = "Pending Cancellation"
        result, _ = await run(
            payload(),
            [row(OLD, "Cancelled"), row(NEW, status)],
            {NEW: details(NEW, fbs_status=status)},
        )
        if result["state"] == "amended":
            self.assertAmended(result, status=status)
        else:
            self.assertUnresolved(result)

    # Regression: the detail view's own status must be live too (a booking
    # cancelled between the listing read and the detail read).
    async def test_replacement_cancelled_between_listing_and_details(self):
        for status in ("Cancelled", "Rejected"):
            with self.subTest(status=status):
                result, _ = await run(
                    payload(),
                    [row(OLD, "Cancelled"), row(NEW)],
                    {NEW: details(NEW, fbs_status=status)},
                )
                self.assertNotEqual(result["state"], "amended")
                self.assertIs(result["action_outcome_verified"], False)


class JournalCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "private/actions.sqlite3"
        self.journal = ActionJournal(self.path)
        self.key = self.journal.comparison_key()

    def unknown_amend(self, operation_id="op-amend", changes=None, at=100.0):
        """An amend whose outcome was unknown; summary as the service stores it."""
        summary = amend_summary(changes, self.key)
        job = Job(operation_id, "amend", at, updated_at=at)
        self.journal.reserve(job, "review-" + operation_id, summary)
        job.status, job.updated_at = "running", at + 1
        self.journal.update(job)
        job.status, job.updated_at = "outcome_unknown", at + 2
        job.error = {"code": "AmendmentOutcomeUnknown"}
        self.journal.update(job)
        return job

    def reconcile_from_journal(self, operation_id, rows, found, complete=True):
        """As after a restart: summary and key both come from the file."""
        journal = ActionJournal(self.path)
        record = journal.get(operation_id)
        data = {
            "operation_id": operation_id,
            "kind": record["kind"],
            "summary": record["summary"],
            "reference_number": (record["result"] or {}).get("reference_number")
            or record["summary"]["reference_number"],
            "verification_key": journal.comparison_key(),
            "submitted": record["status"] == "outcome_unknown",
        }
        result, _ = asyncio.run(run(data, rows, found, complete=complete))
        return result


class JournalReconciliationTests(JournalCase):
    def test_amended_under_a_new_reference_is_recorded_as_verified(self):
        original = self.unknown_amend()
        self.assertEqual(self.journal.unresolved_count(), 1)
        self.assertTrue(self.journal.get(original.id)["reconciliation_required"])
        result = self.reconcile_from_journal(
            original.id, [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        self.assertEqual(result["state"], "amended")
        stored = self.journal.record_reconciliation(original.id, result, 1000.0)
        self.assertEqual(stored["state"], "amended")
        self.assertIs(stored["action_outcome_verified"], True)
        self.assertIs(stored["safe_to_retry"], False)
        self.assertEqual(stored["reference_number"], NEW)
        self.assertEqual(stored["fbs_status"], "Confirmed")
        self.assertIs(stored["source_complete"], True)
        self.assertEqual(stored["observed_at"], 1000.0)
        # Read back from the file, as after a restart.
        record = ActionJournal(self.path).get(original.id)
        self.assertEqual(record["status"], "outcome_unknown")
        self.assertFalse(record["reconciliation_required"])
        self.assertEqual(record["reconciliation"]["state"], "amended")
        self.assertEqual(record["reconciliation"]["reference_number"], NEW)
        self.assertIs(record["reconciliation"]["action_outcome_verified"], True)
        self.assertIs(record["reconciliation"]["safe_to_retry"], False)
        # The reviewed reference stays in the summary.
        self.assertEqual(record["summary"]["reference_number"], OLD)
        self.assertEqual(ActionJournal(self.path).unresolved_count(), 0)

    def test_retry_is_never_marked_safe_for_an_amendment(self):
        original = self.unknown_amend()
        result = self.reconcile_from_journal(
            original.id, [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        # Not even if a caller claims it.
        stored = self.journal.record_reconciliation(
            original.id, {**result, "safe_to_retry": True}, 1000.0
        )
        self.assertIs(stored["action_outcome_verified"], True)
        self.assertIs(stored["safe_to_retry"], False)

    def test_unresolved_replacement_keeps_the_amendment_unresolved(self):
        original = self.unknown_amend()
        cases = {
            "no replacement": ([row(OLD, "Cancelled")], {}, True),
            "two replacements": (
                [row(OLD, "Cancelled"), row(NEW), row(OTHER)],
                {NEW: details(NEW), OTHER: details(OTHER)},
                True,
            ),
            "incomplete listing": (
                [row(OLD, "Cancelled"), row(NEW)],
                {NEW: details(NEW)},
                False,
            ),
            "purpose differs": (
                [row(OLD, "Cancelled"), row(NEW)],
                {NEW: details(NEW, purpose=OLD_PURPOSE)},
                True,
            ),
        }
        for name, (rows, found, complete) in cases.items():
            with self.subTest(name):
                result = self.reconcile_from_journal(original.id, rows, found, complete)
                stored = self.journal.record_reconciliation(original.id, result, 1000.0)
                self.assertEqual(stored["state"], "unresolved")
                self.assertIs(stored["action_outcome_verified"], False)
                self.assertIs(stored["safe_to_retry"], False)
                self.assertEqual(stored["reference_number"], OLD)
                record = self.journal.get(original.id)
                self.assertTrue(record["reconciliation_required"])
                self.assertEqual(self.journal.unresolved_count(), 1)
                # A second amendment of the same reference stays blocked.
                with self.assertRaisesRegex(JournalError, original.id):
                    self.journal.reserve(
                        Job("op-again", "amend", 500.0, updated_at=500.0),
                        "review-again",
                        amend_summary(key=self.key),
                    )

    def test_digest_made_with_another_installation_key_does_not_verify(self):
        # A summary copied from another journal cannot be verified here.
        job = Job("op-foreign", "amend", 100.0, status="outcome_unknown")
        self.journal.reserve(job, "review-foreign", amend_summary(key=OTHER_KEY))
        job.updated_at = 101.0
        self.journal.update(job)
        result = self.reconcile_from_journal(
            job.id, [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        self.assertEqual(result["state"], "unresolved")
        self.assertIs(result["action_outcome_verified"], False)

    def test_recorded_evidence_keeps_no_purpose_text_or_key(self):
        original = self.unknown_amend()
        result = self.reconcile_from_journal(
            original.id, [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        self.journal.record_reconciliation(original.id, result, 1000.0)
        stored = json.dumps(ActionJournal(self.path).history())
        self.assertNotIn(NEW_PURPOSE, stored)
        self.assertNotIn(OLD_PURPOSE, stored)
        self.assertNotIn(self.key.hex(), stored)


class ResultKeysTests(JournalCase):
    RESULT = {
        "status": "verified_amendment",
        "reference_number": NEW,
        "replaced_reference_number": OLD,
        "fbs_status": "Confirmed",
        "room": ROOM,
        "changes": {"purpose": NEW_PURPOSE},
        "submitted": True,
    }

    def verified_amend(self, operation_id="op-verified"):
        job = Job(operation_id, "amend", 100.0, updated_at=100.0)
        self.journal.reserve(job, "review-" + operation_id, amend_summary(key=self.key))
        job.status, job.updated_at = "succeeded", 102.0
        self.journal.update(job, result=copy.deepcopy(self.RESULT))
        return job

    def test_replaced_reference_is_a_result_key(self):
        self.assertIn("replaced_reference_number", RESULT_KEYS)
        self.assertIn("reference_number", RESULT_KEYS)

    def test_both_references_survive_a_restart(self):
        job = self.verified_amend()
        # A restart: a new journal object on the same file.
        reopened = ActionJournal(self.path)
        reopened.recover(200.0)
        expected = {
            "status": "verified_amendment",
            "reference_number": NEW,
            "replaced_reference_number": OLD,
            "fbs_status": "Confirmed",
        }
        record = reopened.get(job.id)
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["result"], expected)
        self.assertFalse(record["reconciliation_required"])
        self.assertEqual(reopened.get(review_id="review-" + job.id)["result"], expected)
        history = reopened.history()
        self.assertEqual(history["total"], 1)
        self.assertEqual(history["actions"][0]["operation_id"], job.id)
        self.assertEqual(history["actions"][0]["result"], expected)
        # The reviewed (old) reference stays in the summary; no purpose text.
        self.assertEqual(history["actions"][0]["summary"]["reference_number"], OLD)
        self.assertNotIn(NEW_PURPOSE, json.dumps(history))

    def test_result_without_a_replacement_has_no_replaced_reference(self):
        job = Job("op-same", "amend", 100.0, updated_at=100.0)
        self.journal.reserve(job, "review-same", amend_summary(key=self.key))
        job.status = "succeeded"
        result = {k: v for k, v in self.RESULT.items() if "replaced" not in k}
        self.journal.update(job, result={**result, "reference_number": OLD})
        stored = ActionJournal(self.path).get(job.id)["result"]
        self.assertEqual(stored["reference_number"], OLD)
        self.assertNotIn("replaced_reference_number", stored)

    def test_replaced_reference_must_be_text(self):
        job = Job("op-odd", "amend", 100.0, updated_at=100.0)
        self.journal.reserve(job, "review-odd", amend_summary(key=self.key))
        job.status = "succeeded"
        self.journal.update(
            job, result={**self.RESULT, "replaced_reference_number": [OLD]}
        )
        stored = ActionJournal(self.path).get(job.id)["result"]
        self.assertNotIn("replaced_reference_number", stored)
        self.assertEqual(stored["reference_number"], NEW)

    def test_later_reconciliation_of_the_verified_row_starts_from_the_new_one(self):
        job = self.verified_amend()
        # reconcile_operation prefers the result's reference: the NEW one.
        result = self.reconcile_from_journal(
            job.id, [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        self.assertEqual(result["state"], "amended")
        self.assertEqual(result["reference_number"], NEW)
        stored = self.journal.record_reconciliation(job.id, result, 1000.0)
        self.assertIs(stored["action_outcome_verified"], True)
        self.assertEqual(stored["reference_number"], NEW)


class ReconcileBackend:
    """Runs the real reconcile() over stand-in reads for the service."""

    def __init__(self):
        self.rows = []
        self.found = {}
        self.complete = True
        self.payloads = []

    async def run(self, kind, data, progress, notify):
        if kind != "reconcile":
            raise AssertionError("only reconciliation is expected here: " + kind)
        self.payloads.append(copy.deepcopy(data))
        result, _ = await run(data, self.rows, self.found, complete=self.complete)
        return result


class ServiceReconciliationTests(unittest.IsolatedAsyncioTestCase):
    """reconcile_operation → reconcile() → journal, after a restart."""

    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "private/actions.sqlite3"
        self.now = 1000.0
        self.backend = ReconcileBackend()
        journal = ActionJournal(self.path)
        self.key = journal.comparison_key()
        self.summary = amend_summary(key=self.key)
        job = Job("op-amend", "amend", 100.0, updated_at=100.0)
        journal.reserve(job, "review-amend", self.summary)
        job.status, job.updated_at = "outcome_unknown", 102.0
        job.error = {"code": "AmendmentOutcomeUnknown"}
        journal.update(job)

    def restart(self):
        service = AgentService(
            backend=self.backend,
            journal=ActionJournal(self.path),
            clock=lambda: self.now,
        )
        self.addAsyncCleanup(service.close)
        return service

    async def reconcile(self, service, operation_id="op-amend"):
        started = service.reconcile_operation(operation_id)
        self.assertEqual(started["kind"], "reconcile")
        job = service.get(started["operation_id"])
        await job.task
        self.assertEqual(job.status, "succeeded", job.error)
        return job

    async def test_replaced_booking_is_reconciled_as_amended_with_the_new_reference(
        self,
    ):
        service = self.restart()
        self.backend.rows = [row(OLD, "Cancelled"), row(NEW)]
        self.backend.found = {NEW: details(NEW)}
        job = await self.reconcile(service)
        sent = self.backend.payloads[-1]
        self.assertEqual(sent["kind"], "amend")
        self.assertEqual(sent["reference_number"], OLD)
        self.assertEqual(sent["verification_key"], self.key)
        self.assertIs(sent["submitted"], True)
        self.assertIn("settled", sent)
        self.assertEqual(job.result["state"], "amended")
        self.assertEqual(job.result["reference_number"], NEW)
        self.assertEqual(job.result["fbs_status"], "Confirmed")
        self.assertIs(job.result["action_outcome_verified"], True)
        self.assertIs(job.result["safe_to_retry"], False)
        self.assertEqual(job.result["original_operation_id"], "op-amend")
        self.assertEqual(job.result["observed_at"], self.now)
        original = service.get("op-amend")
        self.assertEqual(original.status, "outcome_unknown")
        self.assertEqual(original.reconciliation["state"], "amended")
        self.assertEqual(original.reconciliation["reference_number"], NEW)
        self.assertIs(original.reconciliation["action_outcome_verified"], True)
        self.assertIs(original.reconciliation["safe_to_retry"], False)
        record = ActionJournal(self.path).get("op-amend")
        self.assertFalse(record["reconciliation_required"])
        self.assertEqual(ActionJournal(self.path).unresolved_count(), 0)

    async def test_unproven_replacement_leaves_the_amendment_unresolved(self):
        service = self.restart()
        self.backend.rows = [row(OLD, "Cancelled"), row(NEW)]
        self.backend.found = {NEW: details(NEW, purpose=OLD_PURPOSE)}
        job = await self.reconcile(service)
        self.assertEqual(job.result["state"], "unresolved")
        self.assertEqual(job.result["reference_number"], OLD)
        self.assertIs(job.result["action_outcome_verified"], False)
        self.assertIs(job.result["safe_to_retry"], False)
        record = ActionJournal(self.path).get("op-amend")
        self.assertTrue(record["reconciliation_required"])
        self.assertEqual(ActionJournal(self.path).unresolved_count(), 1)
        # Once the listing shows the proof, the same operation resolves.
        self.backend.found = {NEW: details(NEW)}
        self.now += 60
        job = await self.reconcile(service)
        self.assertEqual(job.result["state"], "amended")
        self.assertEqual(job.result["reference_number"], NEW)
        self.assertEqual(ActionJournal(self.path).unresolved_count(), 0)

    async def test_verified_row_with_a_new_reference_is_checked_by_that_reference(
        self,
    ):
        journal = ActionJournal(self.path)
        done = Job("op-verified", "amend", 200.0, updated_at=200.0)
        # Another booking's amendment, so it does not collide with op-amend.
        summary = {**amend_summary(key=self.key), "reference_number": OTHER}
        journal.reserve(done, "review-verified", summary)
        done.status, done.updated_at = "succeeded", 202.0
        journal.update(
            done,
            result={
                "status": "verified_amendment",
                "reference_number": NEW,
                "replaced_reference_number": OTHER,
                "fbs_status": "Confirmed",
            },
        )
        service = self.restart()
        recovered = service.get("op-verified")
        self.assertEqual(recovered.result["reference_number"], NEW)
        self.assertEqual(recovered.result["replaced_reference_number"], OTHER)
        self.backend.rows = [row(OTHER, "Cancelled"), row(NEW)]
        self.backend.found = {NEW: details(NEW)}
        job = await self.reconcile(service, "op-verified")
        self.assertEqual(self.backend.payloads[-1]["reference_number"], NEW)
        self.assertEqual(job.result["state"], "amended")
        self.assertEqual(job.result["reference_number"], NEW)


if __name__ == "__main__":
    unittest.main()


class SubmittedAndNotAmendedTests(unittest.IsolatedAsyncioTestCase):
    """Rules added after review (24 Nov 2026)."""

    async def test_a_replacement_is_followed_only_for_a_submitted_amendment(self):
        for submitted in (False, None):
            with self.subTest(submitted=submitted):
                data = payload()
                if submitted is None:
                    del data["submitted"]
                else:
                    data["submitted"] = submitted
                result, _ = await run(
                    data, [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
                )
                self.assertEqual(result["state"], "unresolved")
                self.assertEqual(result["reference_number"], OLD)
                self.assertIs(result["action_outcome_verified"], False)

    async def test_followed_replacement_names_the_reference_it_replaced(self):
        result, _ = await run(
            payload(), [row(OLD, "Cancelled"), row(NEW)], {NEW: details(NEW)}
        )
        self.assertEqual(result["state"], "amended")
        self.assertEqual(result["reference_number"], NEW)
        self.assertEqual(result["replaced_reference_number"], OLD)

    async def test_same_reference_amendment_names_no_replacement(self):
        result, _ = await run(payload(), [row(OLD)], {OLD: details(OLD)})
        self.assertEqual(result["state"], "amended")
        self.assertIsNone(result["replaced_reference_number"])

    async def test_pending_cancellation_is_not_a_live_replacement(self):
        result, _ = await run(
            payload(),
            [row(OLD, "Cancelled"), row(NEW, "Pending Cancellation")],
            {NEW: details(NEW, fbs_status="Pending Cancellation")},
        )
        self.assertEqual(result["state"], "unresolved")

    async def test_settled_unchanged_live_reference_is_not_amended(self):
        result, _ = await run(
            payload(settled=True),
            [row(OLD)],
            {OLD: details(OLD, purpose=OLD_PURPOSE)},
        )
        self.assertEqual(result["state"], "not_amended")
        self.assertIs(result["action_outcome_verified"], True)
        self.assertIs(result["safe_to_retry"], True)
        self.assertEqual(result["reference_number"], OLD)

    async def test_different_values_do_not_prove_the_original_booking_is_unchanged(
        self,
    ):
        for changed in ("A third purpose", None):
            with self.subTest(purpose=changed):
                result, _ = await run(
                    payload(settled=True),
                    [row(OLD)],
                    {OLD: details(OLD, purpose=changed)},
                )
                self.assertEqual(result["state"], "unresolved")
                self.assertIs(result["safe_to_retry"], False)

    async def test_legacy_summary_without_original_digest_cannot_authorize_retry(self):
        summary = amend_summary()
        summary.pop("original_verification_digest", None)
        result, _ = await run(
            payload(summary, settled=True),
            [row(OLD)],
            {OLD: details(OLD, purpose=OLD_PURPOSE)},
        )
        self.assertEqual(result["state"], "unresolved")
        self.assertIs(result["safe_to_retry"], False)

    async def test_not_amended_needs_every_condition(self):
        cases = {
            "not settled": (payload(settled=False), [row(OLD)], True),
            "incomplete listing": (payload(settled=True), [row(OLD)], False),
            "status changed": (
                payload(settled=True),
                [row(OLD, "Pending Confirmation")],
                True,
            ),
            "a live booking holds the amended slot": (
                payload(settled=True),
                [row(OLD), row(NEW)],
                True,
            ),
            "no key": (
                {**payload(settled=True), "verification_key": None},
                [row(OLD)],
                True,
            ),
        }
        for name, (data, rows, complete) in cases.items():
            with self.subTest(name):
                found = {
                    reference: details(reference, purpose=OLD_PURPOSE)
                    for reference in (OLD, NEW)
                }
                result, _ = await run(data, rows, found, complete=complete)
                self.assertEqual(result["state"], "unresolved")
                self.assertIs(result["safe_to_retry"], False)

    async def test_amended_values_on_the_old_reference_are_never_not_amended(self):
        result, _ = await run(payload(settled=True), [row(OLD)], {OLD: details(OLD)})
        self.assertEqual(result["state"], "amended")


class NotAmendedJournalTests(JournalCase):
    def test_not_amended_is_kept_for_an_amend_and_makes_a_retry_safe(self):
        original = self.unknown_amend()
        stored = self.journal.record_reconciliation(
            original.id,
            {
                "state": "not_amended",
                "action_outcome_verified": True,
                "safe_to_retry": True,
                "reference_number": OLD,
            },
            1000.0,
        )
        self.assertIs(stored["action_outcome_verified"], True)
        self.assertIs(stored["safe_to_retry"], True)
        self.assertEqual(self.journal.unresolved_count(), 0)

    def test_not_amended_counts_for_nothing_on_other_kinds(self):
        job = Job("op-cancel", "cancel", 100.0, updated_at=100.0)
        self.journal.reserve(job, "review-cancel", {"reference_number": OLD})
        job.status = "outcome_unknown"
        self.journal.update(job)
        stored = self.journal.record_reconciliation(
            "op-cancel",
            {
                "state": "not_amended",
                "action_outcome_verified": True,
                "safe_to_retry": True,
            },
            1000.0,
        )
        self.assertIs(stored["action_outcome_verified"], False)
        self.assertIs(stored["safe_to_retry"], False)
