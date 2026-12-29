# -*- coding: utf-8 -*-
"""Telling officers about complaints and handling their replies."""

import logging
import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import mask_phone
from app.db.complaints import (
    awaiting_reason_for,
    complaint_by_alert,
    complaint_by_notification,
    complaint_by_reference,
    mark_resolved,
    officer_for,
    pending_for_officer,
)
from app.db.models import Complaint, Officer
from app.services import messages
from app.services.chatbot_service import VOICE_STATES
from app.services.storage import save_whatsapp_photo, signed_photo_url
from app.state.conversation_state import ConversationState
from app.services.whatsapp_service import (
    OFFICER_PHOTO_TEMPLATE_NAME,
    OFFICER_TEMPLATE_LANG,
    OFFICER_TEMPLATE_NAME,
    message_id_of,
    send_audio_message,
    send_image_message,
    send_officer_alert,
    send_template_message,
    send_text_message,
)

logger = logging.getLogger(__name__)

REFERENCE_PATTERN = re.compile(r"NLG-\d{4}-\d{5}", re.IGNORECASE)

# WhatsApp caps an image caption at 1024 characters; this leaves room for
# the rest of the notice.
MAX_REPLY_LENGTH = 700


async def is_officer_reply(
    session: AsyncSession,
    officer: Officer,
    message: dict,
    state: ConversationState,
) -> bool:
    """Decide whether an officer's message is a resolution, not a new complaint.

    A swipe-reply to one of the officer's complaint alerts always counts,
    with or without a photo. So does a reference number in the text or
    caption. A photo counts unless the sender is mid-complaint and being
    asked for a photo.

    Args:
        session: An open database session.
        officer: The officer who sent the message.
        message: The WhatsApp message object.
        state: The sender's current chatbot state.

    Returns:
        True if the officer handler should take the message.
    """

    replied_to = (message.get("context") or {}).get("id")

    if replied_to and await complaint_by_notification(
        session, replied_to, officer.phone
    ):
        return True

    kind = message.get("type")

    # Accept / Reject taps always belong to the officer handler.
    if _button_choice(message):
        return True

    # The officer tapped Reject and this text is the reason.
    if kind == "text" and await awaiting_reason_for(session, officer.phone):
        return True

    # Officers cannot answer by voice, so the handler tells them that,
    # unless they are recording a complaint of their own.
    if kind == "audio":
        return state not in VOICE_STATES

    if kind == "text":

        text = message["text"]["body"]
    elif kind == "image":
        text = message.get("image", {}).get("caption") or ""
    else:
        return False

    if REFERENCE_PATTERN.search(text):
        return True

    return kind == "image" and state != ConversationState.WAITING_FOR_PHOTO


def _complaint_lines(complaint: Complaint) -> list[str]:
    """The complaint details shown to the officer."""

    lines = [
        f"🆕 *New complaint {complaint.reference_no}*",
        f"Type: {complaint.complaint_type}",
    ]

    if complaint.custom_complaint:
        lines.append(f"Details: {complaint.custom_complaint}")

    if complaint.voice_urls:
        lines.append(f"🎤 Voice messages: {len(complaint.voice_urls)}")

    lines.append(
        f"Area: {complaint.local_body}, Ward {complaint.ward_number}"
    )

    if complaint.location_text:
        lines.append(f"Location: {complaint.location_text}")

    if complaint.latitude is not None and complaint.longitude is not None:
        lines.append(
            "Map: https://maps.google.com/?q="
            f"{complaint.latitude},{complaint.longitude}"
        )

    if complaint.customer_name:
        lines.append(f"Raised by: {complaint.customer_name}")

    return lines


async def _media(path: str) -> dict:
    """A stored photo or recording in the form WhatsApp expects."""

    if "/" not in path:
        # Storage failed when filed, so only the WhatsApp media id is kept.
        return {"id": path}

    return {"link": await signed_photo_url(path)}


async def _send_voices(officer: Officer, complaint: Complaint) -> None:
    """Forward the citizen's voice messages to the officer.

    A failure is logged and does not stop the rest of the alert.
    """

    for path in complaint.voice_urls or []:
        try:
            await send_audio_message(officer.phone, await _media(path))
        except Exception:
            logger.exception(
                "Could not send a voice message of %s to officer %s",
                complaint.reference_no,
                mask_phone(officer.phone),
            )


async def _photo_for(complaint: Complaint) -> dict | None:
    """The citizen's photo in the form WhatsApp expects, or None."""

    if not complaint.photo_url:
        return None

    try:
        return await _media(complaint.photo_url)
    except Exception:
        logger.exception(
            "Could not link photo of %s; alerting without it",
            complaint.reference_no,
        )
        return None


async def notify_officer(
    officer: Officer,
    complaint: Complaint,
) -> str | None:
    """Send a new complaint to its officer with Accept and Reject buttons.

    The citizen's photo, if any, is shown at the top so the officer can
    decide. Falls back to an approved template (with or without an image
    header, both with the same two quick reply buttons) if the officer is
    outside the 24-hour window.

    Args:
        officer: The officer assigned to the complaint.
        complaint: The saved complaint.

    Returns:
        The WhatsApp id of the alert, or None if nothing was delivered.
    """

    image = await _photo_for(complaint)

    lines = _complaint_lines(complaint)
    lines.append("\nPlease tap *Accept* or *Reject*.")

    try:
        response = await send_officer_alert(
            officer.phone, "\n".join(lines), image=image
        )
        logger.info(
            "Officer %s notified of %s by text (photo=%s)",
            mask_phone(officer.phone),
            complaint.reference_no,
            image is not None,
        )
        await _send_voices(officer, complaint)
        return message_id_of(response)
    except Exception:
        logger.warning(
            "Text alert for %s to officer %s refused; trying the template",
            complaint.reference_no,
            mask_phone(officer.phone),
            exc_info=True,
        )

    return await send_officer_template(officer, complaint, image)


async def send_officer_template(
    officer: Officer,
    complaint: Complaint,
    image: dict | None,
) -> str | None:
    """Send the complaint alert as an approved template.

    Templates reach an officer outside WhatsApp's 24-hour window. The
    photo template is used when the citizen sent a photo.

    Args:
        officer: The officer assigned to the complaint.
        complaint: The saved complaint.
        image: The photo from _photo_for, or None.

    Returns:
        The WhatsApp id of the alert, or None if nothing was delivered.
    """

    map_link = (
        f"https://maps.google.com/?q={complaint.latitude},{complaint.longitude}"
        if complaint.latitude is not None and complaint.longitude is not None
        else complaint.location_text or "-"
    )

    complaint_type = complaint.complaint_type

    if complaint.voice_urls:
        # Templates cannot carry audio, and nothing else can be sent until
        # the officer responds. See _handle_choice.
        complaint_type += " (tap Accept to hear the voice message)"

    template = OFFICER_PHOTO_TEMPLATE_NAME if image else OFFICER_TEMPLATE_NAME

    try:
        response = await send_template_message(
            officer.phone,
            template,
            OFFICER_TEMPLATE_LANG,
            [
                complaint.reference_no,
                complaint_type,
                f"{complaint.local_body}, Ward {complaint.ward_number}",
                map_link,
            ],
            header_image=image,
        )
        logger.info(
            "Officer %s notified of %s by template %s",
            mask_phone(officer.phone),
            complaint.reference_no,
            template,
        )
        return message_id_of(response)
    except Exception:
        logger.exception(
            "OFFICER NOT NOTIFIED: %s -> %s",
            complaint.reference_no,
            mask_phone(officer.phone),
        )
        return None


async def resend_alert_as_template(
    session: AsyncSession,
    failed_wamid: str,
) -> None:
    """Resend an officer alert that WhatsApp failed to deliver.

    WhatsApp accepts a free-form alert even when the officer is outside
    the 24-hour window, then reports it as failed (code 131047) a moment
    later. When that happens, the same alert goes out as a template.

    Args:
        session: An open database session.
        failed_wamid: The id of the message that failed.
    """

    complaint = await complaint_by_alert(session, failed_wamid)

    if complaint is None or complaint.officer_status != "pending":
        return

    officer = await officer_for(session, complaint)

    if officer is None:
        return

    logger.info(
        "Alert for %s missed the 24-hour window; resending as a template",
        complaint.reference_no,
    )

    new_id = await send_officer_template(
        officer, complaint, await _photo_for(complaint)
    )

    if new_id:
        complaint.notification_wamid = new_id
        await session.commit()


def _button_choice(message: dict) -> str | None:
    """Return "accept" or "reject" if the officer tapped one of those buttons."""

    kind = message.get("type")

    if kind == "button":
        # Quick-reply button on a template message.
        button = message.get("button") or {}
        label = button.get("payload") or button.get("text") or ""
    elif kind == "interactive":
        reply = (message.get("interactive") or {}).get("button_reply") or {}
        label = reply.get("id") or reply.get("title") or ""
    else:
        return None

    label = label.lower()

    if "accept" in label:
        return "accept"
    if "reject" in label:
        return "reject"
    return None


async def _handle_choice(
    session: AsyncSession,
    officer: Officer,
    choice: str,
    replied_to: str | None,
    from_template: bool = False,
) -> None:
    """Record the officer's Accept or Reject tap on a complaint alert.

    If the alert was a template, accepting also sends the voice messages
    that could not go out with it.
    """

    complaint = None

    if replied_to:
        complaint = await complaint_by_notification(
            session, replied_to, officer.phone
        )

    if complaint is None:
        await send_text_message(
            officer.phone,
            "Please tap Accept or Reject on the complaint alert itself.",
        )
        return

    reference = complaint.reference_no

    if complaint.officer_status != "pending":
        await send_text_message(
            officer.phone,
            f"{reference} is already "
            f"{complaint.officer_status.replace('_', ' ')}.",
        )
        return

    if choice == "accept":
        complaint.officer_status = "accepted"
        complaint.status = "accepted"
        await session.commit()

        logger.info(
            "%s accepted by officer %s", reference, mask_phone(officer.phone)
        )

        # Before the details, so those stay the last message to reply to.
        if from_template:
            await _send_voices(officer, complaint)

        lines = _complaint_lines(complaint)
        lines.append(
            f"\n✅ You accepted this complaint. When it is fixed, reply to "
            f"this message with a *photo*, or send a photo with "
            f"*{reference}* in the caption."
        )

        response = await send_text_message(officer.phone, "\n".join(lines))

        # Let a swipe-reply to this full-details message resolve it too.
        new_id = message_id_of(response)
        if new_id:
            complaint.notification_wamid = new_id
            await session.commit()

        notice = messages.t(complaint.language, "accepted_notice").format(
            reference=reference
        )

        try:
            await send_text_message(complaint.phone_number, notice)
        except Exception:
            logger.exception(
                "Could not tell citizen %s that %s was accepted",
                mask_phone(complaint.phone_number),
                reference,
            )
        return

    complaint.officer_status = "awaiting_reason"
    await session.commit()

    logger.info(
        "%s rejected by officer %s; asking for a reason",
        reference,
        mask_phone(officer.phone),
    )

    await send_text_message(
        officer.phone,
        f"You rejected {reference}. Please type the reason for rejecting it.",
    )


async def _save_rejection(
    session: AsyncSession,
    officer: Officer,
    complaint: Complaint,
    reason: str,
) -> None:
    """Store the rejection reason and tell the citizen."""

    reason = reason.strip()[:1000] or "-"

    complaint.officer_status = "rejected"
    complaint.status = "rejected"
    complaint.rejection_reason = reason
    await session.commit()

    logger.info(
        "%s rejected by officer %s with a reason",
        complaint.reference_no,
        mask_phone(officer.phone),
    )

    await send_text_message(
        officer.phone,
        f"❌ {complaint.reference_no} marked as rejected. "
        "The citizen has been told.",
    )

    notice = messages.t(complaint.language, "rejected_notice").format(
        reference=complaint.reference_no,
        reason=reason,
    )

    try:
        await send_text_message(complaint.phone_number, notice)
    except Exception:
        logger.exception(
            "Could not tell citizen %s that %s was rejected",
            mask_phone(complaint.phone_number),
            complaint.reference_no,
        )



def _officer_reply(text: str) -> str | None:
    """The officer's own words, without the reference number.

    Args:
        text: What the officer typed, as a message or caption.

    Returns:
        The remaining text, or None if there is nothing else.
    """

    return REFERENCE_PATTERN.sub("", text).strip(" \n\t:-,.") or None


def _resolved_notice(
    complaint: Complaint,
    has_photo: bool,
) -> str:
    """Compose what the citizen is told when their complaint is resolved.

    Args:
        complaint: The resolved complaint.
        has_photo: True if the officer's photo goes with the notice.

    Returns:
        The notice in the citizen's language, with the officer's own words
        added if there are any.
    """

    language = complaint.language

    notice = messages.t(language, "resolved_notice").format(
        reference=complaint.reference_no
    )

    if has_photo:
        notice += " " + messages.t(language, "resolved_photo")

    if complaint.officer_reply:
        notice += "\n\n" + messages.t(language, "officer_reply").format(
            reply=complaint.officer_reply[:MAX_REPLY_LENGTH]
        )

    return notice


async def handle_officer_message(
    session: AsyncSession,
    officer: Officer,
    message: dict,
) -> None:
    """Treat an officer's WhatsApp message as a reply to a complaint.

    A photo resolves the complaint named in its caption, or the officer's
    only pending complaint. A text reply resolves only when it names a
    reference number. The photo and the officer's words are forwarded to
    whoever raised it.

    Args:
        session: An open database session.
        officer: The officer who sent the message.
        message: The WhatsApp message object.
    """

    choice = _button_choice(message)

    if choice:
        await _handle_choice(
            session,
            officer,
            choice,
            (message.get("context") or {}).get("id"),
            from_template=message.get("type") == "button",
        )
        return

    if message.get("type") not in ("text", "image"):
        await send_text_message(
            officer.phone,
            "Please reply with *text* or a *photo* only. Voice messages and "
            "other files are not accepted.",
        )
        return

    if message.get("type") == "text":
        waiting = await awaiting_reason_for(session, officer.phone)

        if waiting is not None:
            await _save_rejection(
                session, officer, waiting, message["text"]["body"]
            )
            return

    kind = message.get("type")

    if kind == "image":
        image = message.get("image", {})
        media_id = image.get("id")
        text = image.get("caption") or ""
    else:
        media_id = None
        text = message["text"]["body"]

    match = REFERENCE_PATTERN.search(text)

    # A swipe-reply to the alert names its complaint without typing.
    replied_to = (message.get("context") or {}).get("id")

    complaint = None

    if match:
        complaint = await complaint_by_reference(
            session, match.group(0), officer.phone
        )

        if complaint is None:
            logger.warning(
                "Officer %s tried to resolve %s, which is not theirs",
                mask_phone(officer.phone),
                match.group(0).upper(),
            )
            await send_text_message(
                officer.phone,
                f"{match.group(0).upper()} is not assigned to you.",
            )
            return
    elif replied_to:
        complaint = await complaint_by_notification(
            session, replied_to, officer.phone
        )

    if complaint is None:
        pending = await pending_for_officer(session, officer.phone)

        if media_id is None or not pending:
            logger.info(
                "Officer %s sent no resolvable reply (%d pending)",
                mask_phone(officer.phone),
                len(pending),
            )
            await send_text_message(
                officer.phone,
                (
                    "No pending complaints."
                    if not pending
                    else "To resolve a complaint, send a photo with its "
                    "reference number in the caption.\nPending: "
                    + ", ".join(c.reference_no for c in pending)
                ),
            )
            return

        if len(pending) > 1:
            logger.info(
                "Officer %s has %d pending complaints; asking which one",
                mask_phone(officer.phone),
                len(pending),
            )
            await send_text_message(
                officer.phone,
                "You have several pending complaints. Send the photo "
                "again with the reference number in the caption:\n"
                + "\n".join(c.reference_no for c in pending),
            )
            return

        complaint = pending[0]

    if complaint.officer_status == "resolved":
        logger.info("%s was already resolved", complaint.reference_no)
        await send_text_message(
            officer.phone,
            f"{complaint.reference_no} is already marked resolved.",
        )
        return
    if complaint.officer_status in ("rejected", "awaiting_reason"):
        await send_text_message(
            officer.phone,
            f"{complaint.reference_no} was rejected, so it cannot be resolved.",
        )
        return

    # The citizen sent a photo, so the officer must prove the fix with one.
    if complaint.photo_url and media_id is None:
        logger.info(
            "%s needs a photo to resolve; text reply refused",
            complaint.reference_no,
        )
        await send_text_message(
            officer.phone,
            f"{complaint.reference_no} has a photo from the citizen, so it "
            "can only be resolved with a *photo* of the fixed issue. "
            "Please reply with a photo.",
        )
        return


    photo_path = None

    if media_id:
        try:
            photo_path = await save_whatsapp_photo(
                media_id, f"resolved/{complaint.reference_no}"
            )
        except Exception:
            logger.exception(
                "Could not store resolution photo for %s; keeping media id",
                complaint.reference_no,
            )
            photo_path = media_id

    await mark_resolved(session, complaint, photo_path, _officer_reply(text))

    logger.info(
        "%s resolved by officer %s (photo=%s)",
        complaint.reference_no,
        mask_phone(officer.phone),
        photo_path is not None,
    )

    await send_text_message(
        officer.phone,
        f"✅ {complaint.reference_no} marked as resolved. Thank you.",
    )

    notice = _resolved_notice(complaint, has_photo=bool(media_id))

    try:
        if media_id:
            await send_image_message(
                complaint.phone_number, media_id, caption=notice
            )
        else:
            await send_text_message(complaint.phone_number, notice)
    except Exception:
        logger.exception(
            "Could not tell citizen %s that %s is resolved",
            mask_phone(complaint.phone_number),
            complaint.reference_no,
        )
