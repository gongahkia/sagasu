"""Two FBS behaviours seen live on 27 Nov 2026.

1. A room closed all day shows one DayPilot event whose text is
   "(00:00-00:00) (closed)", running from midnight to the next midnight. It
   is not "(not available)", so the calendar reader used to reject the whole
   search as a layout change.
2. My Bookings lists ten rows a page. A new booking can sort onto a later page,
   so checking only the first page left a real booking "outcome unknown".

Only stand-in pages and mocks are used: nothing reaches FBS or Microsoft.
"""

import unittest
from unittest.mock import AsyncMock, patch

from playwright.async_api import async_playwright

from sagasu.fbs_calendar import calendar_rooms
from sagasu.fbs_client import (
    BookingRequest,
    FBSClient,
    FBSError,
    SearchConfig,
    parse_event_title,
)
from sagasu.fbs_webforms import parse_calendar_document
from tests.test_webforms import calendar_html, event as calendar_event

CLOSED = "(00:00-00:00) (closed)"


class ClosedTitleTests(unittest.TestCase):
    def test_closed_all_day_reads_as_unavailable(self):
        for title in (CLOSED, "(00:00-00:00) (Closed)", "(08:00-10:00)  (closed)"):
            with self.subTest(title=title):
                slot = parse_event_title(title)
                self.assertIsNotNone(slot)
                self.assertEqual(slot.status, "unavailable")

    def test_other_words_stay_unreadable(self):
        for title in ("(00:00-00:00) (closing soon)", "(00:00-00:00) closed", "closed"):
            with self.subTest(title=title):
                self.assertIsNone(parse_event_title(title))


class ClosedRoomInBrowserCalendarTests(unittest.TestCase):
    """As the browser reader sees FBS's scheduler on 11 Dec 2026."""

    def setUp(self):
        self.config = SearchConfig("11-Dec-2026", "13:00", "16:00")
        self.rows = {"Closed room": (0, 25), "Open room": (25, 50)}

    def test_a_closed_room_is_unavailable_and_the_others_are_still_read(self):
        closed = {
            "title": CLOSED,
            "resource_name": "Closed room",
            "start_date": "2026-12-11T00:00:00",
            "end_date": "2026-12-12T00:00:00",
            "top": 1,
            "bottom": 24,
            "height": 23,
        }
        morning = {
            "title": "(00:00-08:30) (not available)",
            "resource_name": "Open room",
            "start_date": "2026-12-11T00:00:00",
            "end_date": "2026-12-11T08:30:00",
            "top": 26,
            "bottom": 49,
            "height": 23,
        }
        rooms = calendar_rooms(
            ["Closed room", "Open room"],
            self.config,
            self.rows,
            [closed, morning],
            2,
        )
        self.assertFalse(rooms[0].is_free("13:00", "16:00"))
        self.assertEqual(
            [(s.start, s.end, s.status) for s in rooms[0].timeslots],
            [("13:00", "16:00", "unavailable")],
        )
        self.assertTrue(rooms[1].is_free("13:00", "16:00"))


class ClosedRoomInHTTPCalendarTests(unittest.TestCase):
    """The HTTP reader takes the title from DayPilot's text, as FBS sends it."""

    def test_closed_text_without_tooltip_blocks_the_whole_window(self):
        config = SearchConfig("10-Nov-2099", "10:00", "12:00")
        closed = calendar_event(
            start="2099-11-10T00:00:00",
            end="2099-11-11T00:00:00",
            text=CLOSED,
            tip=False,
        )
        result = parse_calendar_document(
            calendar_html(events=[closed]), config, ["Room A"]
        )
        self.assertFalse(result.bookable_rooms)
        self.assertEqual(
            [(s.start, s.end, s.status) for s in result.rooms[0].timeslots],
            [("10:00", "12:00", "unavailable")],
        )
        # Closed is not the booking horizon.
        self.assertIsNone(result.booking_horizon)


ROOM = "LKSLIB Project Room 5-6"


def row(reference, date_time, room=ROOM, status="Confirmed"):
    return {
        "reference_number": reference,
        "date_time": date_time,
        "room": room,
        "fbs_status": status,
    }


def listing_page(rows, total):
    """FBS's My Bookings grid: nine cells a row, then the total line."""
    body = "".join(
        "<tr class='row'><td></td><td>%s</td><td>%s</td><td></td><td>%s</td>"
        "<td></td><td></td><td></td><td>%s</td></tr>"
        % (r["reference_number"], r["date_time"], r["room"], r["fbs_status"])
        for r in rows
    )
    return (
        "<div id='GridViewBooking'><div id='GridViewBooking_content'><table><tbody>"
        + body
        + "</tbody></table></div><span>%d ITEM(S) TOTAL</span></div>" % total
    )


class PagedVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        driver = await async_playwright().start()
        self.addAsyncCleanup(driver.stop)
        # A dead proxy: nothing a stand-in misses can reach FBS or Microsoft.
        browser = await driver.chromium.launch(
            headless=True, proxy={"server": "http://127.0.0.1:9"}
        )
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page()
        self.client = FBSClient(progress=AsyncMock())
        self.client.page = self.page
        self.request = BookingRequest(
            search=SearchConfig("11-Dec-2026", "13:00", "16:00"),
            room=ROOM,
            purpose="Study",
            co_booker="FRIEND",
        )

    async def show(self, rows, total):
        content = listing_page(rows, total).replace('"', "&quot;")
        bottom = (
            "<div id='MyBookingsTab'>My Bookings</div>"
            '<iframe name="frameContent" srcdoc="' + content + '"></iframe>'
        ).replace('"', "&quot;")
        await self.page.set_content(
            '<iframe name="frameBottom" srcdoc="' + bottom + '"></iframe>'
        )
        for _ in range(50):
            frame = self.page.frame(name="frameContent")
            if frame and await frame.locator("#GridViewBooking").count():
                return
            await self.page.wait_for_timeout(100)
        self.fail("stand-in listing did not load")

    async def test_a_booking_on_a_later_page_is_found_by_reading_all_pages(self):
        first = [
            row("BK-%03d" % n, "%02d-Dec-2026 (Mon) 10:00 - 13:00 (3hrs)" % n)
            for n in range(1, 11)
        ]
        await self.show(first, 14)
        everything = first + [
            row("BK-20261127-000003", "11-Dec-2026 (Fri) 13:00 - 16:00 (3hrs)",
                status="Pending Confirmation"),  # fmt: skip
        ]
        reader = AsyncMock(
            return_value={"bookings": everything, "total": 11, "complete": True}
        )
        with patch("sagasu.fbs_account.read_bookings", reader):
            result = await self.client._verify_booking(self.request)
        self.assertEqual(result["reference_number"], "BK-20261127-000003")
        self.assertEqual(result["fbs_status"], "Pending Confirmation")
        reader.assert_awaited_once()

    async def test_a_single_page_listing_needs_no_paged_read(self):
        await self.show([row("BK-1", "11-Dec-2026 (Fri) 13:00 - 16:00 (3hrs)")], 1)
        reader = AsyncMock()
        with patch("sagasu.fbs_account.read_bookings", reader):
            result = await self.client._verify_booking(self.request)
        self.assertEqual(result["reference_number"], "BK-1")
        reader.assert_not_awaited()

    async def test_a_first_page_match_still_requires_complete_unique_live_evidence(
        self,
    ):
        slot = "11-Dec-2026 (Fri) 13:00 - 16:00 (3hrs)"
        await self.show([row("BK-OLD", slot, status="Cancelled")], 12)
        for rows, complete, expected in (
            (
                [row("BK-OLD", slot, status="Cancelled"), row("BK-NEW", slot)],
                True,
                "BK-NEW",
            ),
            ([row("BK-A", slot), row("BK-B", slot)], True, None),
            ([row("BK-NEW", slot)], False, None),
        ):
            with self.subTest(complete=complete, expected=expected):
                reader = AsyncMock(
                    return_value={"bookings": rows, "complete": complete}
                )
                with (
                    patch("sagasu.fbs_account.read_bookings", reader),
                    patch.object(self.page, "wait_for_timeout", AsyncMock()),
                ):
                    if expected is None:
                        with self.assertRaises(FBSError):
                            await self.client._verify_booking(self.request)
                    else:
                        result = await self.client._verify_booking(self.request)
                        self.assertEqual(result["reference_number"], expected)
                self.assertGreater(reader.await_count, 0)

    async def test_paged_read_ignores_cancelled_and_needs_exactly_one_live_match(self):
        await self.show([row("BK-0", "01-Dec-2026 (Tue) 10:00 - 13:00 (3hrs)")], 12)
        slot = "11-Dec-2026 (Fri) 13:00 - 16:00 (3hrs)"
        cases = {
            "cancelled one ignored": (
                [row("BK-OLD", slot, status="Cancelled"), row("BK-NEW", slot)],
                "BK-NEW",
            ),
            "pending cancellation ignored": (
                [
                    row("BK-OLD", slot, status="Pending Cancellation"),
                    row("BK-NEW", slot),
                ],
                "BK-NEW",
            ),
            "unknown status ignored": (
                [row("BK-X", slot, status="Unrecognized"), row("BK-NEW", slot)],
                "BK-NEW",
            ),
            "another room ignored": (
                [row("BK-X", slot, room="Other room"), row("BK-NEW", slot)],
                "BK-NEW",
            ),
            "another time ignored": (
                [
                    row("BK-X", "11-Dec-2026 (Fri) 13:00 - 17:00 (4hrs)"),
                    row("BK-NEW", slot),
                ],
                "BK-NEW",
            ),
            "two live bookings are ambiguous": (
                [row("BK-A", slot), row("BK-B", slot)],
                None,
            ),
        }
        for name, (rows, expected) in cases.items():
            with self.subTest(name):
                reader = AsyncMock(
                    return_value={"bookings": rows, "total": 2, "complete": True}
                )
                with (
                    patch("sagasu.fbs_account.read_bookings", reader),
                    patch.object(self.page, "wait_for_timeout", AsyncMock()),
                ):
                    if expected is None:
                        with self.assertRaises(FBSError):
                            await self.client._verify_booking(self.request)
                    else:
                        result = await self.client._verify_booking(self.request)
                        self.assertEqual(result["reference_number"], expected)

    async def test_an_incomplete_listing_never_verifies(self):
        await self.show([row("BK-0", "01-Dec-2026 (Tue) 10:00 - 13:00 (3hrs)")], 12)
        reader = AsyncMock(
            return_value={
                "bookings": [row("BK-NEW", "11-Dec-2026 (Fri) 13:00 - 16:00 (3hrs)")],
                "total": 12,
                "complete": False,
            }
        )
        with (
            patch("sagasu.fbs_account.read_bookings", reader),
            patch.object(self.page, "wait_for_timeout", AsyncMock()),
        ):
            with self.assertRaises(FBSError):
                await self.client._verify_booking(self.request)
        self.assertEqual(reader.await_count, 3)


if __name__ == "__main__":
    unittest.main()
