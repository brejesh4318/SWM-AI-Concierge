from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api.admin import _complaint, photo_url
from app.db import complaints as db
from app.services import messages
from app.services import officer_service as os_
from app.state.conversation_state import ConversationState as S
from tests.conftest import make_complaint_dict


@pytest.fixture
def wa(monkeypatch):
    """Stub every outgoing WhatsApp / storage call."""
    stubs = {
        "text": AsyncMock(return_value={"messages": [{"id": "wamid.T"}]}),
        "template": AsyncMock(return_value={"messages": [{"id": "wamid.TPL"}]}),
        "image": AsyncMock(return_value={}),
        "audio": AsyncMock(return_value={}),
        "photo": AsyncMock(return_value="resolved/NLG/m.jpeg"),
    }
    monkeypatch.setattr(os_, "send_text_message", stubs["text"])
    monkeypatch.setattr(os_, "send_template_message", stubs["template"])
    monkeypatch.setattr(os_, "send_image_message", stubs["image"])
    monkeypatch.setattr(os_, "send_audio_message", stubs["audio"])
    monkeypatch.setattr(os_, "save_whatsapp_photo", stubs["photo"])
    monkeypatch.setattr(os_, "send_officer_alert", stubs["text"])
    monkeypatch.setattr(
        os_,
        "signed_photo_url",
        AsyncMock(return_value="https://example.test/photo.jpg"),
    )

    return stubs


async def filed(session, **over):
    row = await db.save_complaint(session, make_complaint_dict(**over))
    await session.commit()
    return row


def text_msg(body, **extra):
    return {"type": "text", "text": {"body": body}, **extra}


def image_msg(caption=None, **extra):
    image = {"id": "m1"}
    if caption:
        image["caption"] = caption
    return {"type": "image", "image": image, **extra}


# ---------- is_officer_reply ----------


async def test_is_reply_by_context(session, officer):
    c = await filed(session)
    c.notification_wamid = "wamid.N"
    await session.commit()
    msg = text_msg("done", context={"id": "wamid.N"})
    assert await os_.is_officer_reply(session, officer, msg, S.START)


async def test_is_reply_by_reference_in_text_and_caption(session, officer):
    assert await os_.is_officer_reply(
        session, officer, text_msg("fixed nlg-2026-00001"), S.START
    )
    assert await os_.is_officer_reply(
        session, officer, image_msg("NLG-2026-00001"), S.START
    )


async def test_is_reply_plain_text_is_not(session, officer):
    assert not await os_.is_officer_reply(
        session, officer, text_msg("hello"), S.START
    )


async def test_is_reply_photo_depends_on_state(session, officer):
    assert await os_.is_officer_reply(session, officer, image_msg(), S.START)
    assert not await os_.is_officer_reply(
        session, officer, image_msg(), S.WAITING_FOR_PHOTO
    )


async def test_is_reply_other_types(session, officer):
    msg = {"type": "location", "location": {}}
    assert not await os_.is_officer_reply(session, officer, msg, S.START)


# ---------- notify_officer ----------


async def test_notify_text_success(session, officer, wa):
    c = await filed(session, custom_complaint="bad smell")
    assert await os_.notify_officer(officer, c) == "wamid.T"
    body = wa["text"].await_args.args[1]
    assert c.reference_no in body and "bad smell" in body
    assert "maps.google.com" in body and "Asha" in body
    wa["template"].assert_not_awaited()


async def test_notify_falls_back_to_template(session, officer, wa):
    wa["text"].side_effect = RuntimeError("outside window")
    c = await filed(session)
    assert await os_.notify_officer(officer, c) == "wamid.TPL"
    params = wa["template"].await_args.args[3]
    assert params[0] == c.reference_no and "maps.google.com" in params[3]


async def test_notify_template_uses_location_text_without_coords(
    session, officer, wa
):
    wa["text"].side_effect = RuntimeError
    c = await filed(session, latitude=None, longitude=None)
    await os_.notify_officer(officer, c)
    assert wa["template"].await_args.args[3][3] == "Main road"


async def test_notify_returns_none_when_all_fail(session, officer, wa):
    wa["text"].side_effect = RuntimeError
    wa["template"].side_effect = RuntimeError
    c = await filed(session)
    assert await os_.notify_officer(officer, c) is None


# ---------- handle_officer_message ----------


async def test_resolve_by_reference_with_photo(session, officer, wa):
    c = await filed(session)
    await os_.handle_officer_message(
        session, officer, image_msg(c.reference_no)
    )
    assert c.officer_status == "resolved"
    assert c.resolved_photo_url == "resolved/NLG/m.jpeg"
    wa["photo"].assert_awaited_once_with("m1", f"resolved/{c.reference_no}")
    wa["image"].assert_awaited_once()
    assert wa["image"].await_args.args[0] == c.phone_number


async def test_resolve_by_reply_context_text_only(session, officer, wa):
    c = await filed(session)
    c.notification_wamid = "wamid.N"
    await session.commit()
    await os_.handle_officer_message(
        session, officer, text_msg("done", context={"id": "wamid.N"})
    )
    assert c.officer_status == "resolved"
    wa["photo"].assert_not_awaited()
    # citizen gets a text notice, not an image
    assert wa["text"].await_args_list[-1].args[0] == c.phone_number


async def test_reference_not_assigned(session, officer, wa):
    await os_.handle_officer_message(
        session, officer, text_msg("NLG-2026-99999")
    )
    assert "not assigned" in wa["text"].await_args.args[1]


async def test_no_pending(session, officer, wa):
    await os_.handle_officer_message(session, officer, text_msg("hi"))
    assert wa["text"].await_args.args[1] == "No pending complaints."


async def test_text_without_reference_lists_pending(session, officer, wa):
    c = await filed(session)
    await os_.handle_officer_message(session, officer, text_msg("hi"))
    msg = wa["text"].await_args.args[1]
    assert c.reference_no in msg and "send a photo" in msg
    assert c.officer_status == "pending"


async def test_photo_single_pending_resolves_it(session, officer, wa):
    c = await filed(session)
    await os_.handle_officer_message(session, officer, image_msg())
    assert c.officer_status == "resolved"


async def test_photo_with_many_pending_asks_for_reference(
    session, officer, wa
):
    a = await filed(session)
    b = await filed(session)
    await os_.handle_officer_message(session, officer, image_msg())
    msg = wa["text"].await_args.args[1]
    assert a.reference_no in msg and b.reference_no in msg
    assert a.officer_status == "pending"


async def test_already_resolved(session, officer, wa):
    c = await filed(session)
    await db.mark_resolved(session, c, None)
    await os_.handle_officer_message(
        session, officer, text_msg(c.reference_no)
    )
    assert "already marked resolved" in wa["text"].await_args.args[1]
    wa["image"].assert_not_awaited()


async def test_storage_failure_falls_back_to_media_id(session, officer, wa):
    wa["photo"].side_effect = RuntimeError("storage down")
    c = await filed(session)
    await os_.handle_officer_message(
        session, officer, image_msg(c.reference_no)
    )
    assert c.resolved_photo_url == "m1"


async def test_citizen_notice_failure_is_swallowed(session, officer, wa):
    wa["image"].side_effect = RuntimeError
    c = await filed(session)
    await os_.handle_officer_message(
        session, officer, image_msg(c.reference_no)
    )
    assert c.officer_status == "resolved"


# ---------- resend_alert_as_template ----------


async def test_failed_alert_is_resent_as_template(session, officer, wa):
    c = await filed(session)
    c.notification_wamid = "wamid.FAILED"
    await session.commit()

    await os_.resend_alert_as_template(session, "wamid.FAILED")

    wa["template"].assert_awaited_once()
    assert c.notification_wamid == "wamid.TPL"


async def test_failed_alert_not_resent_once_handled(session, officer, wa):
    c = await filed(session)
    c.notification_wamid = "wamid.FAILED"
    c.officer_status = "accepted"
    await session.commit()

    await os_.resend_alert_as_template(session, "wamid.FAILED")
    await os_.resend_alert_as_template(session, "wamid.UNKNOWN")

    wa["template"].assert_not_awaited()


# ---------- Accept / Reject buttons ----------


def button_msg(label, wamid="wamid.N"):
    return {
        "type": "button",
        "button": {"payload": label, "text": label},
        "context": {"id": wamid},
    }


async def test_accept_does_not_resolve(session, officer, wa):
    c = await filed(session)
    c.notification_wamid = "wamid.N"
    await session.commit()

    await os_.handle_officer_message(session, officer, button_msg("Accept"))

    assert c.officer_status == "accepted"
    assert c.resolved_at is None
    wa["image"].assert_not_awaited()


async def test_reject_asks_reason_then_tells_citizen(session, officer, wa):
    c = await filed(session)
    c.notification_wamid = "wamid.N"
    await session.commit()

    await os_.handle_officer_message(session, officer, button_msg("Reject"))
    assert c.officer_status == "awaiting_reason"

    await os_.handle_officer_message(
        session, officer, text_msg("Not in my ward")
    )

    assert c.officer_status == "rejected"
    assert c.rejection_reason == "Not in my ward"
    assert wa["text"].await_args_list[-1].args[0] == c.phone_number
    assert "Not in my ward" in wa["text"].await_args_list[-1].args[1]


async def test_button_tap_routes_to_officer(session, officer):
    assert await os_.is_officer_reply(
        session, officer, button_msg("Accept", "wamid.ANY"), S.START
    )


# ---------- photo required when the citizen sent one ----------


async def test_text_reply_refused_when_citizen_sent_photo(session, officer, wa):
    c = await filed(session, photo_media_id="918/abc.jpeg")
    c.notification_wamid = "wamid.N"
    await session.commit()

    await os_.handle_officer_message(
        session, officer, text_msg("done", context={"id": "wamid.N"})
    )

    assert c.officer_status == "pending"
    assert "photo" in wa["text"].await_args.args[1]


async def test_photo_reply_resolves_when_citizen_sent_photo(session, officer, wa):
    c = await filed(session, photo_media_id="918/abc.jpeg")

    await os_.handle_officer_message(
        session, officer, image_msg(c.reference_no)
    )

    assert c.officer_status == "resolved"


# ---------- the officer's words reach the citizen ----------


async def test_text_reply_is_forwarded_to_citizen(session, officer, wa):
    c = await filed(session)
    c.notification_wamid = "wamid.N"
    await session.commit()

    await os_.handle_officer_message(
        session, officer, text_msg("Speaker repaired", context={"id": "wamid.N"})
    )

    phone, notice = wa["text"].await_args_list[-1].args
    assert phone == c.phone_number
    assert c.reference_no in notice
    assert "Officer's reply: Speaker repaired" in notice
    assert c.officer_reply == "Speaker repaired"
    assert _complaint(c, officer.name)["officer_reply"] == "Speaker repaired"
    assert "Photo" not in notice


async def test_photo_caption_is_forwarded_in_citizen_language(session, officer, wa):
    c = await filed(session, language="ta")

    await os_.handle_officer_message(
        session, officer, image_msg(f"{c.reference_no}: Cleared {'x' * 2000}")
    )

    notice = wa["image"].await_args.kwargs["caption"]
    assert messages.t("ta", "resolved_photo") in notice
    assert "அலுவலரின் பதில்: Cleared" in notice
    assert len(notice) <= 1024
    # The message is cut to fit WhatsApp; the saved reply is not.
    assert c.officer_reply == f"Cleared {'x' * 2000}"


async def test_reference_only_reply_adds_no_reply_line(session, officer, wa):
    c = await filed(session)
    await os_.handle_officer_message(session, officer, image_msg(c.reference_no))
    assert "Officer's reply" not in wa["image"].await_args.kwargs["caption"]
    assert c.officer_reply is None


@pytest.mark.parametrize("language", ["en", "ta"])
async def test_accept_tells_citizen_once(session, officer, wa, language):
    c = await filed(session, language=language)
    c.notification_wamid = "wamid.N"
    await session.commit()

    await os_.handle_officer_message(session, officer, button_msg("Accept"))
    # The officer's confirmation is now the message a swipe-reply points to.
    await os_.handle_officer_message(session, officer, button_msg("Accept", "wamid.T"))

    sent = [call.args for call in wa["text"].await_args_list]
    expected = messages.t(language, "accepted_notice").format(reference=c.reference_no)
    assert [text for to, text in sent if to == c.phone_number] == [expected]


async def test_accept_survives_citizen_notice_failure(session, officer, wa):
    c = await filed(session)
    c.notification_wamid = "wamid.N"
    await session.commit()
    wa["text"].side_effect = [{"messages": [{"id": "wamid.T"}]}, RuntimeError]

    await os_.handle_officer_message(session, officer, button_msg("Accept"))

    assert c.officer_status == "accepted"


# ---------- voice messages ----------

VOICES = ["919811111111/a.ogg", "rawid"]


async def test_voices_follow_the_alert(session, officer, wa):
    c = await filed(session, voice_media_ids=VOICES)
    await os_.notify_officer(officer, c)

    assert "Voice messages: 2" in wa["text"].await_args.args[1]
    assert [call.args for call in wa["audio"].await_args_list] == [
        (officer.phone, {"link": "https://example.test/photo.jpg"}),
        (officer.phone, {"id": "rawid"}),
    ]


async def test_voice_failure_does_not_lose_the_alert(session, officer, wa):
    wa["audio"].side_effect = RuntimeError
    c = await filed(session, voice_media_ids=VOICES)
    assert await os_.notify_officer(officer, c) == "wamid.T"
    wa["template"].assert_not_awaited()


async def test_template_alert_sends_voices_on_accept(session, officer, wa):
    c = await filed(session, voice_media_ids=VOICES)
    wa["text"].side_effect = RuntimeError
    c.notification_wamid = await os_.notify_officer(officer, c)
    await session.commit()
    assert "voice message" in wa["template"].await_args.args[3][1]
    wa["audio"].assert_not_awaited()

    wa["text"].side_effect = None
    await os_.handle_officer_message(session, officer, button_msg("Accept", "wamid.TPL"))
    assert wa["audio"].await_count == 2


async def test_normal_alert_does_not_repeat_voices_on_accept(session, officer, wa):
    c = await filed(session, voice_media_ids=VOICES)
    c.notification_wamid = "wamid.N"
    await session.commit()
    tap = {
        "type": "interactive",
        "interactive": {"button_reply": {"id": "accept", "title": "Accept"}},
        "context": {"id": "wamid.N"},
    }
    await os_.handle_officer_message(session, officer, tap)
    assert c.officer_status == "accepted"
    wa["audio"].assert_not_awaited()


async def test_officer_voice_reply_is_refused(session, officer, wa):
    c = await filed(session)
    c.notification_wamid = "wamid.N"
    await session.commit()
    msg = {"type": "audio", "audio": {"id": "v"}, "context": {"id": "wamid.N"}}

    assert await os_.is_officer_reply(session, officer, msg, S.START)
    await os_.handle_officer_message(session, officer, msg)

    assert c.officer_status == "pending"
    wa["text"].assert_awaited_once()
    assert "*text* or a *photo*" in wa["text"].await_args.args[1]


async def test_officer_can_record_their_own_complaint(session, officer):
    msg = {"type": "audio", "audio": {"id": "v"}}
    assert await os_.is_officer_reply(session, officer, msg, S.COMPLETED)
    assert not await os_.is_officer_reply(session, officer, msg, S.WAITING_FOR_VOICE)


async def test_admin_signs_only_whole_voice_paths(session, officer, monkeypatch):
    c = await filed(session, voice_media_ids=VOICES)
    assert _complaint(c, None)["voice_urls"] == VOICES
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = MagicMock(
        status_code=200, json=lambda: {"signedURL": "/s"}
    )
    monkeypatch.setattr("app.api.admin.httpx.AsyncClient", lambda **kw: client)

    assert (await photo_url(VOICES[0], session))["url"].endswith("/s")
    for bad in ("919811111111/a", "%", "other/x.ogg"):
        with pytest.raises(HTTPException):
            await photo_url(bad, session)
