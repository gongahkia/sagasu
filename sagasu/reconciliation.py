"""Read-only evidence for uncertain writes. Absence is never proof of success."""

import re

from .repeat import booking_window
from .fbs_account import read_bookings, read_task_list


def identity(kind, summary):
    keys = (
        ("room", "date", "start_time", "end_time")
        if kind == "book"
        else ("reference_number",)
    )
    if not all(isinstance(summary.get(key), str) and summary[key] for key in keys):
        return None
    return (kind, *(summary[key].strip().casefold() for key in keys))


# A cancel that FBS took would show as cancelled (or pending cancellation) at
# once. Unchanged this long after the attempt, it did not take effect.
CANCEL_SETTLE_SECONDS = 15 * 60


def evidence(
    state, *, verified=False, reference=None, status=None, complete=False, retry=False
):
    return {
        "state": state,
        "action_outcome_verified": verified,
        "safe_to_retry": retry,
        "reference_number": reference,
        "fbs_status": status,
        "source_complete": complete,
        "message": {
            "confirmed": "The exact booking reference is confirmed in FBS.",
            "pending_confirmation": "The exact booking reference exists and still requires confirmation.",
            "cancelled": "The exact reference is marked cancelled in FBS.",
            "not_cancelled": "FBS still shows the exact reference unchanged well after the attempt, so the cancellation did not take effect. A new cancellation may be prepared.",
            "not_amended": "FBS still shows the exact reference live, unchanged and without the amended values well after the attempt, so the amendment did not take effect. A new one may be prepared.",
            "not_approved": "FBS still lists the exact task unchanged and pending well after the attempt, so the approval or confirmation did not take effect. A new one may be prepared.",
            "approved": "The exact task is marked approved; booking confirmation is a separate status.",
            "amended": "The booking shows the requested amended fields; inspect its actual FBS status for confirmation. When replaced_reference_number is set, FBS's edit cancelled that reference and reference_number is the amended booking.",
            "matching_booking_found": "A matching booking exists, but it cannot be attributed to the interrupted action without its reference. Do not submit another booking.",
            "not_found": "No matching record was found in the checked rows. Absence does not prove the action failed or a cancellation succeeded.",
            "unresolved": "The current records do not prove the action outcome. Inspect FBS before any retry.",
            "ambiguous": "Multiple records match. The interrupted action cannot be uniquely reconciled.",
        }[state],
    }


def replacement_rows(listing, reference, summary):
    """Live bookings, other than reference, in the amended room and time."""
    wanted = identity("book", summary)
    rows = []
    from .amendments import live_status

    for row in listing["bookings"]:
        if row["reference_number"] == reference or not live_status(row["fbs_status"]):
            continue
        try:
            window = booking_window(row)
        except ValueError:
            continue
        if wanted and identity("book", {**row, **window}) == wanted:
            rows.append(row)
    return rows


async def reconcile(client, payload):
    kind = payload["kind"]
    summary = payload["summary"]
    known_ref = payload.get("reference_number") or summary.get("reference_number")
    if kind == "approve_task":
        listing = await read_task_list(client)
        matches = [r for r in listing["tasks"] if r["reference_number"] == known_ref]
        if len(matches) > 1:
            return evidence("ambiguous", complete=listing["complete"])
        normalized_task = (
            " ".join(matches[0]["status"].split()).casefold()
            if len(matches) == 1
            else ""
        )
        if (
            len(matches) == 1
            and payload.get("settled") is True
            and listing.get("complete") is True
            and isinstance(summary.get("status"), str)
            and normalized_task == " ".join(summary["status"].split()).casefold()
            and re.search(r"\bpending\b|\bawaiting\b", normalized_task)
            and all(
                isinstance(summary.get(k), str)
                and summary[k]
                and matches[0].get(k) == summary[k]
                for k in ("room", "date_time")
            )
        ):
            # Same pending status, room and time as when it was reviewed.
            return evidence(
                "not_approved",
                verified=True,
                reference=known_ref,
                status=matches[0]["status"],
                complete=True,
                retry=True,
            )
        if len(matches) == 1 and normalized_task in {
            "approved",
            "confirmed",
            "completed",
        }:
            result = evidence(
                "approved",
                verified=True,
                reference=known_ref,
                complete=listing["complete"],
            )
            result["booking_status_verified"] = False
            return result
        return evidence(
            "unresolved" if matches else "not_found",
            reference=known_ref,
            complete=listing["complete"],
        )
    listing = await read_bookings(client)
    matches = []
    for row in listing["bookings"]:
        if known_ref:
            if row["reference_number"] == known_ref:
                matches.append(row)
        elif kind == "book":
            try:
                window = booking_window(row)
            except ValueError:
                continue
            if identity("book", {**row, **window}) == identity("book", summary):
                matches.append(row)
    if not matches:
        return evidence("not_found", reference=known_ref, complete=listing["complete"])
    if len(matches) != 1:
        return evidence("ambiguous", complete=listing["complete"])
    row = matches[0]
    status = row["fbs_status"]
    normalized = status.strip().casefold()
    if kind == "amend":
        from .amendments import live_status, matches_digest, observed_values
        from .booking_details import read_booking_details

        target, replaced, live = known_ref, None, status
        if re.fullmatch(r"cancell?ed", normalized):
            # FBS's edit cancels the booking and saves a new one with a new
            # reference (seen live 23 Nov 2026). Follow it only for an
            # amendment that was submitted, and only when exactly one live
            # booking holds the amended room and time.
            replacements = replacement_rows(listing, known_ref, summary)
            if (
                payload.get("submitted") is not True
                or listing.get("complete") is not True
                or len(replacements) != 1
            ):
                return evidence(
                    "unresolved",
                    reference=known_ref,
                    status=status,
                    complete=listing["complete"],
                )
            target, replaced = replacements[0]["reference_number"], known_ref
            live = replacements[0]["fbs_status"]
        details = await read_booking_details(
            client, target, source="bookings", include_additional=True
        )
        shown = details.get("fbs_status")
        shown = shown if isinstance(shown, str) and shown.strip() else None
        key = payload.get("verification_key")
        same_booking = (
            details.get("reference_verified") is True
            and details.get("reference_number") == target
            and details.get("room") == summary.get("room")
        )
        if (
            same_booking
            and all(
                details.get(field) == summary.get(field)
                for field in ("date", "start_time", "end_time")
            )
            and isinstance(key, bytes)
            and matches_digest(key, summary, observed_values(details))
            and live_status(live)
            and (shown is None or live_status(shown))
        ):
            result = evidence(
                "amended",
                verified=True,
                reference=target,
                status=live,
                complete=listing["complete"],
            )
            result["replaced_reference_number"] = replaced
            return result
        if (
            replaced is None
            and same_booking
            and payload.get("settled") is True
            and listing.get("complete") is True
            and isinstance(summary.get("fbs_status"), str)
            and normalized == " ".join(summary["fbs_status"].split()).casefold()
            and live_status(normalized)
            and not replacement_rows(listing, known_ref, summary)
            and isinstance(key, bytes)
            and matches_digest(
                key,
                {
                    **summary,
                    "verification_digest": summary.get("original_verification_digest"),
                },
                observed_values(details),
            )
        ):
            # A saved FBS edit cancels the old reference at once. Still live,
            # with its original changed-field values well after the attempt,
            # it was not amended.
            return evidence(
                "not_amended",
                verified=True,
                reference=known_ref,
                status=status,
                complete=True,
                retry=True,
            )
        return evidence(
            "unresolved",
            reference=known_ref,
            status=status,
            complete=listing["complete"],
        )
    if kind == "book":
        try:
            match_identity = identity("book", {**row, **booking_window(row)})
        except ValueError:
            match_identity = None
        if match_identity != identity("book", summary):
            return evidence(
                "unresolved",
                reference=known_ref,
                status=status,
                complete=listing["complete"],
            )
        if not known_ref:
            return evidence(
                "matching_booking_found",
                reference=row["reference_number"],
                status=status,
                complete=listing["complete"],
            )
        if normalized in {"confirmed", "pending confirmation"}:
            return evidence(
                "confirmed" if normalized == "confirmed" else "pending_confirmation",
                verified=True,
                reference=known_ref,
                status=status,
                complete=listing["complete"],
            )
    if kind == "cancel" and normalized in {"cancelled", "canceled"}:
        # Reference plus immutable identity guards a changed/stale source record.
        if any(
            row.get(k) != summary.get(k)
            for k in ("room", "date_time")
            if summary.get(k)
        ):
            return evidence(
                "unresolved",
                reference=known_ref,
                status=status,
                complete=listing["complete"],
            )
        return evidence(
            "cancelled",
            verified=True,
            reference=known_ref,
            status=status,
            complete=listing["complete"],
        )
    if (
        kind == "cancel"
        and payload.get("settled") is True
        and listing["complete"] is True
        and isinstance(summary.get("fbs_status"), str)
        and normalized == summary["fbs_status"].strip().casefold()
        and "cancel" not in normalized
        and all(
            isinstance(summary.get(k), str) and summary[k] and row.get(k) == summary[k]
            for k in ("room", "date_time")
        )
    ):
        # Same status, room and time as when the cancellation was reviewed.
        return evidence(
            "not_cancelled",
            verified=True,
            reference=known_ref,
            status=status,
            complete=True,
            retry=True,
        )
    return evidence(
        "unresolved", reference=known_ref, status=status, complete=listing["complete"]
    )
