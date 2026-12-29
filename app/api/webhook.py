import logging
import os
from app.core.logging import bind_user, mask_phone, timed
from app.db.complaints import (
    already_saved,
    officer_by_phone,
    officer_for,
    save_complaint,
)
from app.db.session import SessionLocal
from app.services.officer_service import (
    handle_officer_message,
    is_officer_reply,
    notify_officer,
    resend_alert_as_template,
)

from app.state.conversation_manager import (
    get_state,
    load_user,
    persist_user,
    set_state,
)
from app.state.conversation_state import ConversationState


from dotenv import load_dotenv
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from app.services import local_bodies, messages

from app.services.chatbot_service import (
    apply_language,
    build_receipt,
    get_completed_complaint,
    language_of,
    local_body_context,
    select_block,
    select_local_body,
    select_local_body_type,
    show_more_local_bodies,
    process_location_message,
    process_photo_message,
    process_text_message,
    process_voice_message,
    refuse_voice,
)

from app.services.storage import save_whatsapp_photo
from app.services.whatsapp_service import (
    send_block_menu,
    send_complaint_menu,
    send_language_menu,
    send_local_body_menu,
    send_local_body_type_menu,
    send_photo_question,
    send_text_message,
    send_voice_question,
)

load_dotenv()

logger = logging.getLogger(__name__)

router = APIRouter()

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN")


@router.get("/webhook")
async def verify_webhook(request: Request):
    """Answer Meta's webhook verification handshake.

    Args:
        request: The incoming GET request carrying the hub.mode,
            hub.verify_token and hub.challenge query parameters.

    Returns:
        A plain-text response echoing the challenge if the mode is
        'subscribe' and the token matches VERIFY_TOKEN. Otherwise a 403
        response with the text 'Verification failed'.
    """

    params = request.query_params

    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode == "subscribe" and token == VERIFY_TOKEN:

        logger.info("Webhook verification succeeded")

        return PlainTextResponse(
            challenge or ""
        )

    logger.warning(
        "Webhook verification failed (mode=%s, token_matched=%s)",
        mode,
        token == VERIFY_TOKEN,
    )

    return PlainTextResponse(
        "Verification failed",
        status_code=403,
    )
def _sender_of(data: dict):
    """Dig the phone number out before the main handler runs.

    Args:
        data: The parsed JSON body of a WhatsApp webhook call.

    Returns:
        The sender's phone number, or None if the payload holds no
        message (for example a delivery receipt or status update).
    """

    try:
        value = data["entry"][0]["changes"][0]["value"]
        return value["messages"][0]["from"]
    except (KeyError, IndexError, TypeError):
        return None


def _log_failed_deliveries(data: dict) -> list[str]:
    """Log any message WhatsApp accepted but could not deliver.

    Meta reports these later in a status update, not in the send reply,
    so without this a failed officer alert leaves no trace.

    Args:
        data: The parsed JSON body of a WhatsApp webhook call.

    Returns:
        Ids of messages that failed because the recipient is outside the
        24-hour window (code 131047), so they can be resent as templates.
    """

    try:
        statuses = data["entry"][0]["changes"][0]["value"].get("statuses") or []
    except (KeyError, IndexError, TypeError, AttributeError):
        return []

    outside_window = []

    for status in statuses:
        if status.get("status") != "failed":
            continue

        for error in status.get("errors") or [{}]:
            logger.error(
                "DELIVERY FAILED to %s (message %s): code %s, %s. %s",
                mask_phone(status.get("recipient_id")),
                status.get("id"),
                error.get("code"),
                error.get("title"),
                (error.get("error_data") or {}).get("details", ""),
            )

            if error.get("code") == 131047 and status.get("id"):
                outside_window.append(status["id"])

    return outside_window


@router.post("/webhook")
async def receive_webhook(request: Request):
    """Receive a WhatsApp webhook call and handle the user's message.

    Loads the sender's saved conversation from the database, processes
    the message, and always saves the conversation again afterwards.

    Args:
        request: The incoming POST request with the webhook JSON body.

    Returns:
        A dictionary with a 'status' key set to 'received'.
    """

    data = await request.json()

    sender = _sender_of(data)

    if sender is None:
        # Delivery receipts and status updates carry no message.
        failed = _log_failed_deliveries(data)

        if failed:
            async with SessionLocal() as session:
                for wamid in failed:
                    try:
                        await resend_alert_as_template(session, wamid)
                    except Exception:
                        logger.exception("Could not resend alert %s", wamid)
                        await session.rollback()

        logger.debug("Ignoring webhook call with no message")
        return {"status": "received"}

    bind_user(sender)

    async with SessionLocal() as session:
        
        with timed("load_user"):
            await load_user(sender, session)

        try:
            with timed("officer_by_phone"):
                officer = await officer_by_phone(session, sender)

            message = data["entry"][0]["changes"][0]["value"]["messages"][0]

            logger.info(
                "Incoming %s message %s (state=%s, officer=%s)",
                message.get("type"),
                message.get("id"),
                get_state(sender).value,
                officer is not None,
            )

            if officer is not None and await is_officer_reply(
                session,
                officer,
                message,
                get_state(sender),
            ):
                logger.info("Routing message to the officer handler")

                try:
                    await handle_officer_message(session, officer, message)
                except Exception:
                    logger.exception("Officer handler failed")
                    await session.rollback()

                return {"status": "received"}

            return await _process(data, session)

        finally:
            with timed("persist_user"):
                await persist_user(sender, session)


async def _process(data: dict, session=None):
    """Route one incoming WhatsApp message to the chatbot and reply.

    Handles text, interactive (list and button replies), location and
    image messages. Anything else gets an 'unsupported' reply. The
    chatbot's result is then turned into the matching WhatsApp message
    or menu. Any error is printed and swallowed so WhatsApp does not
    keep retrying the delivery.

    Args:
        data: The parsed JSON body of a WhatsApp webhook call.

    Returns:
        A dictionary with a 'status' key set to 'received'.
    """

    try:


        value = (
            data["entry"][0]
            ["changes"][0]
            ["value"]
        )

        contacts = value.get(
            "contacts",
            [],
        )

        incoming_messages = value.get(
            "messages",
            [],
        )

        if not incoming_messages:
            return {
                "status": "received",
            }

        message = incoming_messages[0]

        sender = message.get("from")

        message_type = message.get(
            "type"
        )

        # ----------------------------------------
        # SAVE USER DETAILS
        # ----------------------------------------

        if contacts:

            profile = contacts[0].get(
                "profile",
                {},
            )

            customer_name = profile.get(
                "name"
            )

            if customer_name:
                from app.state.conversation_manager import save_data

                save_data(
                    sender,
                    "customer_name",
                    customer_name,
                )

        from app.state.conversation_manager import save_data

        save_data(
            sender,
            "phone_number",
            sender,
        )

        # ----------------------------------------
        # TEXT MESSAGE
        # ----------------------------------------

        if message_type == "text":

            message_text = message[
                "text"
            ]["body"]

            result = process_text_message(
                user_id=sender,
                message=message_text,
            )

        # ----------------------------------------
        # INTERACTIVE MESSAGE
        # ----------------------------------------

        elif message_type == "interactive":

            interactive = message.get(
                "interactive",
                {},
            )

            interactive_type = interactive.get(
                "type"
            )

            if interactive_type == "list_reply":

                reply = interactive.get(
                    "list_reply",
                    {},
                )

                reply_id = reply.get(
                    "id"
                )

                if reply_id in local_bodies.TYPE_IDS:

                    result = select_local_body_type(
                        user_id=sender,
                        body_type=local_bodies.TYPE_IDS[
                            reply_id
                        ],
                    )

                elif reply_id in local_bodies.BLOCK_IDS:

                    result = select_block(
                        user_id=sender,
                        block=local_bodies.BLOCK_IDS[
                            reply_id
                        ],
                    )

                elif reply_id == local_bodies.MORE_ID:

                    result = show_more_local_bodies(
                        user_id=sender,
                    )

                elif local_bodies.index_for_row(
                    reply_id
                ) is not None:

                    result = select_local_body(
                        user_id=sender,
                        index=local_bodies.index_for_row(
                            reply_id
                        ),
                    )

                # Convert complaint ID to
                # the corresponding numeric choice
                elif reply_id is not None:

                    complaint_id_to_number = {
                        "complaint_1": "1",
                        "complaint_2": "2",
                        "complaint_3": "3",
                        "complaint_4": "4",
                        "complaint_5": "5",
                        "complaint_6": "6",
                    }

                    selected_option = (
                        complaint_id_to_number.get(
                            reply_id
                        )
                    )

                    if selected_option:

                        # Tapping the complaint list again at the voice
                        # question changes the complaint. Otherwise "1"
                        # and "2" would be read as Yes and No.
                        if get_state(sender) in (
                            ConversationState.ASKING_FOR_VOICE,
                            ConversationState.WAITING_FOR_VOICE,
                        ):
                            set_state(
                                sender,
                                ConversationState.WAITING_FOR_COMPLAINT,
                            )

                        result = process_text_message(
                            user_id=sender,
                            message=selected_option,
                        )

                    else:

                        result = {
                            "type": "text",
                            "message": messages.t(
                                language_of(sender),
                                "invalid_option",
                            ),
                        }

            elif interactive_type == "button_reply":

                reply = interactive.get(
                    "button_reply",
                    {},
                )

                reply_id = reply.get(
                    "id"
                )

                if reply_id in messages.LANGUAGE_IDS:

                    result = apply_language(
                        user_id=sender,
                        language=messages.LANGUAGE_IDS[
                            reply_id
                        ],
                    )

                elif reply_id in ("voice_yes", "voice_no"):

                    if get_state(sender) in (
                        ConversationState.ASKING_FOR_VOICE,
                        ConversationState.WAITING_FOR_VOICE,
                    ):
                        result = process_text_message(
                            user_id=sender,
                            message=reply_id.removeprefix("voice_"),
                        )
                    else:
                        # An old button, tapped after moving on. Passing it
                        # on would answer whatever is being asked now.
                        result = {
                            "type": "text",
                            "message": messages.t(
                                language_of(sender),
                                "invalid_option",
                            ),
                        }

                elif reply_id == "photo_yes":

                    result = process_text_message(
                        user_id=sender,
                        message="yes",
                    )

                elif reply_id == "photo_no":

                    result = process_text_message(
                        user_id=sender,
                        message="no",
                    )

                else:

                    result = {
                        "type": "text",
                        "message": messages.t(
                            language_of(sender),
                            "invalid_option",
                        ),
                    }

            else:

                result = {
                    "type": "text",
                    "message": messages.t(
                        language_of(sender),
                        "use_options",
                    ),
                }

        # ----------------------------------------
        # LOCATION MESSAGE
        # ----------------------------------------

        elif message_type == "location":

            location = message.get(
                "location",
                {},
            )

            latitude = location.get(
                "latitude"
            )

            longitude = location.get(
                "longitude"
            )

            if latitude and longitude:

                result = process_location_message(
                    user_id=sender,
                    latitude=latitude,
                    longitude=longitude,
                )

            else:

                result = {
                    "type": "text",
                    "message": messages.t(
                        language_of(sender),
                        "location_unreadable",
                    ),
                }

        # ----------------------------------------
        # IMAGE MESSAGE
        # ----------------------------------------

        elif message_type == "image":

            image = message.get(
                "image",
                {},
            )

            media_id = image.get(
                "id"
            )

            if media_id:

                try:
                    photo_path = await save_whatsapp_photo(
                        media_id,
                        sender,
                    )
                except Exception:
                    # Keep the complaint flowing; the media ID is still stored.
                    logger.exception(
                        "Could not store photo %s; keeping the media id",
                        media_id,
                    )
                    photo_path = media_id

                result = process_photo_message(
                    user_id=sender,
                    media_id=photo_path,
                )

            else:

                result = {
                    "type": "text",
                    "message": messages.t(
                        language_of(sender),
                        "photo_unreadable",
                    ),
                }

        # ----------------------------------------
        # VOICE MESSAGE
        # ----------------------------------------

        elif message_type == "audio":

            media_id = (message.get("audio") or {}).get("id")

            result = refuse_voice(sender)

            if result is None and not media_id:

                result = {
                    "type": "text",
                    "message": messages.t(
                        language_of(sender),
                        "voice_unreadable",
                    ),
                }

            elif result is None:

                try:
                    voice_path = await save_whatsapp_photo(
                        media_id,
                        sender,
                    )
                except Exception:
                    # Keep the complaint flowing; the media ID is still stored.
                    logger.exception(
                        "Could not store voice message %s; keeping the media id",
                        media_id,
                    )
                    voice_path = media_id

                result = process_voice_message(
                    user_id=sender,
                    media_id=voice_path,
                )

        # ----------------------------------------
        # UNSUPPORTED MESSAGE
        # ----------------------------------------

        else:

            result = {
                "type": "text",
                "message": messages.t(
                    language_of(sender),
                    "unsupported",
                ),
            }

        # ----------------------------------------
        # SEND RESPONSE
        # ----------------------------------------

        result_type = result["type"]

        language = language_of(sender)

        logger.info(
            "Replying with %s (language=%s, state=%s)",
            result_type,
            language or "-",
            get_state(sender).value,
        )

        if result_type == "language_menu":

            await send_language_menu(
                recipient_phone=sender,
            )

        elif result_type == "complaint_menu":

            await send_complaint_menu(
                recipient_phone=sender,
                language=language,
            )

        elif result_type == "local_body_type_menu":

            await send_local_body_type_menu(
                recipient_phone=sender,
                language=language,
            )

        elif result_type == "block_menu":

            await send_block_menu(
                recipient_phone=sender,
                language=language,
                body_type=local_body_context(
                    sender
                )["body_type"],
            )

        elif result_type == "local_body_menu":

            context = local_body_context(sender)

            await send_local_body_menu(
                recipient_phone=sender,
                language=language,
                body_type=context["body_type"],
                block=context["block"],
                offset=context["offset"],
            )

        elif result_type == "voice_question":

            await send_voice_question(
                recipient_phone=sender,
                language=language,
            )

        elif result_type == "photo_question":

            await send_photo_question(
                recipient_phone=sender,
                language=language,
            )

        elif result_type == "text":

            await send_text_message(
                recipient_phone=sender,
                message=result["message"],
            )

        elif result_type == "completed":

            complaint = get_completed_complaint(
                sender
            )

            wamid = message.get("id")

            saved = await already_saved(session, wamid)

            is_new = saved is None

            if is_new:
                saved = await save_complaint(
                    session,
                    complaint,
                    wamid=wamid,
                )

                await session.commit()

                logger.info(
                    "Complaint %s saved (type=%s, local_body=%s)",
                    saved.reference_no,
                    saved.complaint_type,
                    saved.local_body,
                )
            else:
                logger.warning(
                    "Duplicate delivery of %s; complaint %s already saved",
                    wamid,
                    saved.reference_no,
                )

            officer = await officer_for(session, saved)

            if officer is None:
                logger.warning(
                    "Complaint %s has no active officer for %s",
                    saved.reference_no,
                    saved.local_body,
                )

            if is_new and officer is not None:
                saved.notification_wamid = await notify_officer(
                    officer, saved
                )

                await session.commit()

            await send_text_message(
                recipient_phone=sender,
                message=build_receipt(
                    language,
                    saved.reference_no,
                    complaint,
                    has_officer=officer is not None,
                ),
            )

        return {
            "status": "received",
        }

    except Exception:

        logger.exception("Webhook processing error")

        if session is not None:
            await session.rollback()

        try:
            sender = _sender_of(data)

            if sender is not None:
                await send_text_message(
                    recipient_phone=sender,
                    message=messages.t(
                        language_of(sender),
                        "error_try_again",
                    ),
                )

        except Exception:
            logger.exception(
                "Could not send the error notice to %s",
                mask_phone(sender),
            )

        return {
            "status": "received",
        }