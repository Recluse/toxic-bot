"""
handlers/messages.py — Main incoming message handler.

Decision tree for every non-command message (text / photo / voice / audio):

    1. Extract text: transcribe voice, describe photo if no caption.
    2. Ignore messages shorter than min_words (after extraction).
    3. In PRIVATE chat: always reply at toxicity level 5, skip frequency gate.
    4. Is this a reply TO A BOT MESSAGE?
           → Check user cooldown.
           → If OK: collect reply chain → get_reply → respond.
    5. Is this a reply to any other message?
           → Collect reply chain for context.
           → Fall through to frequency check.
    6. Frequency check: increment per-chat counter, fire when
       counter >= random(freq_min, freq_max).
    7. If frequency check passes: get_reply → respond.

voice/audio → transcriber → plain text → normal pipeline
photo       → vision model → description → normal pipeline
"""

import asyncio
from datetime import datetime, timezone
import html
import logging
import random
import re
import time
from collections import defaultdict

from telegram import Update
from telegram.constants import ChatAction, ChatType, ParseMode
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import ContextTypes

import ai.directives as directives_ai
import ai.summarizer as summarizer
import db.chat_settings as settings_db
import db.history as history_db
import db.metrics as metrics_db
import db.owner_directives as owner_directives_db
import db.untouchables as untouchables_db
import db.user_profiles as profiles_db
from ai.client import vision_completion
from ai.modes import BotMode
from config import config
from ai.responder import get_reply
from ai.transcriber import transcribe
from ai.vision import build_vision_message, get_image_base64
from db.chats import upsert_chat
from i18n import get_text
from utils.rate_limiter import check_and_set, check_and_set_quip, check_pm_media_quota, check_pm_text_quota
from utils.prompt_injection_guard import (
    build_injection_payload,
    detect_prompt_injection,
    log_injection_event,
    notify_superadmins_injection_event,
)
from utils.admin_check import is_owner, is_superadmin
from utils.reply_chain import collect_chain
from utils.tg_sender import resolve_message_actor
from utils.tg_format import render_for_telegram, strip_to_plain

logger = logging.getLogger(__name__)

# Per-chat message counters for frequency gating.
# Resets to 0 each time the bot decides to reply.
_msg_counters: dict[int, int] = defaultdict(int)

# Random auto-replies are allowed only for fresh messages to avoid necroposting
# old threads after reconnects/restarts or delayed updates. The cap is tight
# on purpose — by the time we react to the trigger message, several newer
# messages may already exist, and a reply threaded to a now-stale message
# reads as "the bot is necroposting".
_RANDOM_REPLY_MAX_AGE_SEC = 30

# Any reply (not only the random path) to a message older than this is logged as
# a NECROPOST warning with full provenance. The server otherwise records only
# WHEN a message was processed, never its authored date or edit-status — so an
# "why did the bot answer a months-old message?" case is impossible to explain
# after the fact. This makes the next one explainable from one grep.
_NECROPOST_WARN_DAYS = 1.0

# Canned "you're poking too fast" replies, sent WITHOUT the LLM when a user hits
# the per-user reply cooldown (one question a minute), in the bot's toxic voice.
_COOLDOWN_QUIPS = [
    "Тормози, гений. Один вопрос в минуту — я тебе не справочное бюро для нетерпеливых.",
    "Не части. Минута паузы — авось за это время до тебя что-нибудь да дойдёт.",
    "Куда гонишь? Один вопрос в минуту. Дай мне насладиться тишиной от тебя.",
    "Лимит — один вопрос в минуту. Слишком много чести — дёргать меня чаще.",
    "Полегче. Я тебе не автомат с газировкой — не жми на кнопку каждые пять секунд.",
    "Минуту подожди. Очередь из твоих гениальных вопросов обрабатывается… медленно.",
]

# Neutral, persona-free prompt for the vision DESCRIBE pass. The vision model
# ONLY ever sees the raw image + this instruction — never the user's own text and
# never the toxic persona — so it doesn't refuse ("не могу комментировать
# изображения"). The resulting factual description is handed to the TEXT model,
# which composes the actual reply. Asking it to quote any visible text keeps
# text-heavy images (tweet screenshots, memes) usable downstream.
_VISION_DESCRIBE_PROMPT = (
    "Опиши это изображение максимально подробно и фактологично: что на нём "
    "изображено — объекты, люди, происходящее, стиль. Если на картинке есть "
    "текст, приведи его дословно. Кириллический текст приводи РОВНО кириллицей — "
    "не транслитерируй его в латиницу (например, надпись «ВАКУУМ» — это «ВАКУУМ», "
    "а не «BAKYUM»). Только нейтральное описание, без оценок, "
    "шуток и комментариев."
)


# --- "Передай хозяину" relay (added 2026-09-17) ---
# Anyone can leave a note for the bot's owner by saying "передай хозяину / папочке /
# создателю …"; the bot forwards it to the owner's private chat. Detected before the
# length/frequency gates (a short "передай папочке привет" still goes through) and
# after the injection guard (a blocked injection is never relayed). Rate-limited to
# one relay per user per minute so nobody can flood the owner's DMs.
_RELAY_RE = re.compile(
    r"(?:переда(?:й|йте|ть|йка)|скажи(?:те)?|донеси(?:те)?|доложи(?:те)?|сообщи(?:те)?|"
    r"tell|pass)\b"
    r"(?:[\s,]+\w+){0,4}?[\s,]+"
    r"(?:хозя(?:ин|ину|йке|ев)|владельц\w*|создател\w*|господ(?:ар|ин)\w*|власник\w*|"
    r"пап(?:е|очк\w*|ик\w*|аш\w*|ан\w*|ул\w*)|owner|master|creator)",
    re.IGNORECASE,
)
_RELAY_COOLDOWN_SEC = 60.0
_relay_last: dict[int, float] = {}
_RELAY_CONFIRMS = [
    "Передала. Не то чтобы он ждал именно этого.",
    "Донесла куда надо. Ответа не жди.",
    "Отправила хозяину. Он, наверное, в восторге.",
    "Передам. В историю переписки это вряд ли войдёт, но передам.",
    "Ушло хозяину. Дальше — не моя забота.",
]


def _relay_allowed(user_id: int) -> bool:
    """One relay per user per minute — keeps the owner's DMs from being flooded."""
    now = time.monotonic()
    if now - _relay_last.get(user_id, 0.0) < _RELAY_COOLDOWN_SEC:
        return False
    _relay_last[user_id] = now
    return True


async def _relay_to_owner(context, chat, message, user_id, username, is_channel_sender) -> None:
    """Forward a 'передай хозяину' note to the owner's private chat, with context."""
    owner_id = config.owner.user_id
    if not owner_id:
        return
    text = (message.text or message.caption or "").strip()
    handle = getattr(getattr(message, "from_user", None), "username", None)
    who = html.escape(str(username or "аноним"))
    if handle:
        who += f" (@{html.escape(handle)})"
    if is_channel_sender:
        who += " (от имени канала)"
    chat_title = html.escape(str(getattr(chat, "title", None) or "ЛС"))
    chat_username = getattr(chat, "username", None)
    link = f"\n🔗 https://t.me/{chat_username}/{message.message_id}" if chat_username else ""
    media = ""
    if message.photo:
        media = "\n[во вложении было фото]"
    elif message.voice or message.audio:
        media = "\n[во вложении было голосовое/аудио]"
    body = (
        "📨 <b>Передача «хозяину»</b>\n"
        f"От: {who} · id <code>{user_id}</code>\n"
        f"Чат: {chat_title} · <code>{chat.id}</code>{link}\n\n"
        f"{html.escape(text) or '(пустой текст)'}{media}"
    )
    try:
        await context.bot.send_message(chat_id=owner_id, text=body, parse_mode=ParseMode.HTML)
        logger.info("Relay to owner from user_id=%d chat_id=%d", user_id, chat.id)
    except Exception as exc:
        logger.warning("Relay to owner failed (user_id=%d chat_id=%d): %s", user_id, chat.id, exc)


def _message_age_seconds(message) -> float:
    msg_date = getattr(message, "date", None)
    if msg_date is None:
        return 0.0

    if msg_date.tzinfo is None:
        msg_date = msg_date.replace(tzinfo=timezone.utc)

    age = (datetime.now(timezone.utc) - msg_date.astimezone(timezone.utc)).total_seconds()
    return max(age, 0.0)


def _fmt_dt(dt) -> str | None:
    """Format a datetime as UTC ISO for logs; None-safe."""
    if dt is None:
        return None
    try:
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return str(dt)


async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """
    Core message handler — handles text, photo, voice, and audio messages.
    Applies all filtering and frequency logic before calling the LLM.
    """
    message = update.effective_message
    user    = update.effective_user
    chat    = update.effective_chat

    if not message or not chat:
        return

    # Ignore edited messages — the bot replies only to NEW messages. Re-processing
    # an edit re-answers the (often old) message: a "necropost" when the edit lands
    # hours later (confirmed 2026-08-26 via the provenance log — edited_update=True
    # on a ~14h-old reply-to-bot), or a double reply when a user quickly fixes a
    # typo. The reply-to-bot / mention / owner branches have no age gate, so an edit
    # must be dropped here before any of them fire.
    if update.edited_message is not None or update.edited_channel_post is not None:
        logger.debug(
            "Ignored edited message chat_id=%d msg_id=%s",
            chat.id, getattr(message, "message_id", None),
        )
        return

    chat_id = chat.id
    is_pm   = chat.type == ChatType.PRIVATE

    user_id, username, is_channel_sender = resolve_message_actor(message, user)
    if user_id is None:
        return

    # Ignore ordinary bot/service users, but keep channel-origin messages
    # (sender_chat) so each channel gets a distinct identity in history.
    if (not is_channel_sender) and user and (user_id == 777000 or user.is_bot):
        logger.debug("Ignored service/bot sender chat_id=%d user_id=%d", chat_id, user_id)
        return

    # Owner check — toxic persona is replaced with a loyal-assistant prompt
    # for messages from OWNER_USER_ID or sent on behalf of OWNER_CHANNEL_ID.
    # Auto-forwards from the owner's channel into its linked discussion group
    # are broadcasts to subscribers, not messages directed at the bot — they
    # carry sender_chat = OWNER_CHANNEL_ID + is_automatic_forward=True, and
    # must NOT enter owner mode (would otherwise daddy-mode every channel post
    # publicly in the discussion group).
    sender_chat_id = message.sender_chat.id if message.sender_chat else None
    is_linked_channel_post = bool(getattr(message, "is_automatic_forward", False))
    from_owner = (
        is_owner(user.id if user else None, sender_chat_id)
        and not is_linked_channel_post
    )
    if from_owner:
        logger.info(
            "Owner detected chat_id=%d user_id=%s sender_chat_id=%s",
            chat_id, user.id if user else None, sender_chat_id,
        )

    # Superadmins bypass every rate limit / hourly quota — "no limits, only him".
    is_super = is_superadmin(user_id)

    # --- Load settings and auto-register chat ---
    settings = await settings_db.get_or_create(chat_id)
    await upsert_chat(
        chat_id,
        chat.title or "",
        chat.type,
        username=getattr(chat, "username", None),
    )

    # Ensure the user is registered in the profile table so admins can see them.
    # This also gives a stable place to store the username even if no profile has
    # yet been generated via summarization.
    await profiles_db.get_or_create(chat_id, user_id, username)

    lang         = settings["lang"]
    toxicity     = settings["toxicity_level"]
    freq_min     = settings["freq_min"]
    freq_max     = settings["freq_max"]
    cooldown_sec = settings["reply_cooldown_sec"]
    chain_depth  = settings["reply_chain_depth"]
    min_words    = settings["min_words"]

    # Users in untouchable list are ignored in regular chat mode.
    # /explain is handled by a dedicated command handler and still works.
    if not is_pm and await untouchables_db.is_protected(chat_id, user_id):
        logger.debug("Ignored untouchable user chat_id=%d user_id=%d", chat_id, user_id)
        return

    if await untouchables_db.is_globally_protected(user_id):
        logger.debug("Ignored globally untouchable user chat_id=%d user_id=%d", chat_id, user_id)
        return

    # --- Extract text from different message types ---
    text:         str | None = None
    image_base64: str | None = None
    photo_file_id: str | None = None

    if message.text:
        await metrics_db.increment("processed_text")
        await metrics_db.increment_chat_metric(chat_id, "processed_text")
        if is_pm and not is_super and not check_pm_text_quota(chat_id, user_id):
            await message.reply_text(get_text("pm_text_hour_limit", lang))
            return
        text = message.text.strip()

    elif message.voice or message.audio:
        await metrics_db.increment("processed_voice")
        await metrics_db.increment_chat_metric(chat_id, "processed_voice")
        if is_pm and not is_super and not check_pm_media_quota(chat_id, user_id):
            await message.reply_text(get_text("pm_media_hour_limit", lang))
            return

        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        file_id  = (message.voice or message.audio).file_id
        is_voice = message.voice is not None
        try:
            text = await transcribe(context.bot, file_id, is_voice=is_voice)
            logger.debug("Transcribed voice chat_id=%d user_id=%d len=%d",
                         chat_id, user_id, len(text))
        except Exception as exc:
            logger.error("Transcription failed chat_id=%d: %s", chat_id, exc)
            return

    elif message.photo:
        await metrics_db.increment("processed_image")
        await metrics_db.increment_chat_metric(chat_id, "processed_image")
        if is_pm and not is_super and not check_pm_media_quota(chat_id, user_id):
            await message.reply_text(get_text("pm_media_hour_limit", lang))
            return

        # Do not call the vision model unless we decide to reply.
        # Determine word count from caption only (if any) for gating.
        photo_file_id = message.photo[-1].file_id
        text = (message.caption or "").strip()

    # If the user has no photo of their own but is REPLYING to a photo (the image
    # lives in the parent message — e.g. "@bot это правда?" под скрином), pick up
    # THAT photo so the bot answers about the image instead of hallucinating.
    #
    # This DELIBERATELY includes forwarded parents: when someone comments in the
    # thread under a forwarded post, the forwarded image is context the bot must
    # read AND recognise (owner rule). We do not spontaneously reply to a bare
    # forward (that's gated below via is_forward_like), but a photo in the thread
    # above a real reply is always fair game for vision.
    if not photo_file_id and message.reply_to_message and message.reply_to_message.photo:
        photo_file_id = message.reply_to_message.photo[-1].file_id

    if not text and not photo_file_id:
        return

    bot_id          = context.bot.id
    bot_username    = (getattr(context.bot, "username", None) or "").lower()
    is_reply_to_bot = (
        message.reply_to_message is not None
        and message.reply_to_message.from_user is not None
        and message.reply_to_message.from_user.id == bot_id
    )
    mentions_bot = bool(bot_username) and bool(text) and (
        f"@{bot_username}" in text.lower()
    )
    # Owner trigger: in groups the bot answers any owner message only when the
    # owner explicitly addresses the bot (reply to bot message OR @-mention).
    # min_words / frequency / cooldown are all bypassed in that case.
    is_owner_trigger = from_owner and (is_reply_to_bot or mentions_bot)

    detection = detect_prompt_injection(text)
    if detection.blocked:
        is_visible_block = is_pm or is_reply_to_bot
        await metrics_db.increment_chat_metric(chat_id, "prompt_injection_blocked")
        await metrics_db.increment_chat_metric(
            chat_id,
            "prompt_injection_visible" if is_visible_block else "prompt_injection_silent",
        )

        payload = build_injection_payload(
            chat=chat,
            actor_id=user_id,
            actor_username=getattr(user, "username", None),
            actor_full_name=(getattr(user, "full_name", None) if user else username),
            actor_is_channel_sender=is_channel_sender,
            message_text=text,
            source=detection.source or "unknown",
            reason=detection.reason or "unknown",
        )

        log_injection_event(
            chat=chat,
            actor_id=user_id,
            actor_username=getattr(user, "username", None),
            actor_full_name=(getattr(user, "full_name", None) if user else username),
            actor_is_channel_sender=is_channel_sender,
            message_text=text,
            source=detection.source or "unknown",
            reason=detection.reason or "unknown",
        )
        await notify_superadmins_injection_event(payload, context.bot)

        # In groups, only react when user directly replies to the bot.
        # For random chat messages, silently drop here.
        if is_visible_block:
            await context.bot.send_message(
                chat_id=chat_id,
                text=get_text("prompt_injection_blocked", lang),
                reply_to_message_id=message.message_id,
            )
        else:
            logger.debug(
                "Ignored prompt-injection-like text in group message chat_id=%d user_id=%d source=%s",
                chat_id,
                user_id,
                detection.source,
            )
        return

    # --- 1. Word count gate (skip in PM — PM always responds) ---
    word_count = len(text.split())
    logger.info(
        "Message received chat_id=%d user_id=%d words=%d min_words=%d type=%s",
        chat_id, user_id, word_count, min_words,
        "voice" if message.voice else "photo" if message.photo else "text",
    )

    # Relay "передай хозяину / папочке …" notes to the owner's PM (any length,
    # bypasses the gates below). Never fires for the owner talking to themselves.
    if not from_owner and _RELAY_RE.search(text):
        if _relay_allowed(user_id):
            await _relay_to_owner(context, chat, message, user_id, username, is_channel_sender)
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=random.choice(_RELAY_CONFIRMS),
                    reply_to_message_id=message.message_id,
                )
            except Exception as exc:
                logger.debug("Relay confirm send failed chat_id=%d: %s", chat_id, exc)
        else:
            logger.debug("Relay rate-limited chat_id=%d user_id=%d", chat_id, user_id)
        return

    if (
        not is_pm
        and word_count < min_words
        and not photo_file_id
        and not is_owner_trigger
        and not mentions_bot
        and not is_reply_to_bot
    ):
        logger.debug("Too short (%d < %d) — ignored chat_id=%d", word_count, min_words, chat_id)
        return

    is_any_reply = message.reply_to_message is not None
    is_forwarded = any([
        getattr(message, "forward_origin", None),
        getattr(message, "forward_from", None),
        getattr(message, "forward_from_chat", None),
        getattr(message, "forward_sender_name", None),
        getattr(message, "forward_date", None),
    ])
    is_forward_like = is_forwarded or is_linked_channel_post

    # --- Collect reply chain context ---
    extra_context: list[dict] = []
    if is_any_reply:
        extra_context = await collect_chain(message, bot_id, max_depth=chain_depth)

    should_reply = False
    llm_reason: str | None = None

    # --- In PM: always reply ---
    if is_pm:
        should_reply = True
        llm_reason = "pm_always_reply"

    # --- Owner addresses the bot (reply-to-bot or @mention): always reply, no gates ---
    elif is_owner_trigger:
        should_reply = True
        llm_reason = (
            "owner_reply_to_bot" if is_reply_to_bot else "owner_at_mention"
        )

    # --- 2. Direct reply to bot OR @-mention → always reply if cooldown allows ---
    elif is_reply_to_bot or mentions_bot:
        if is_super or check_and_set(chat_id, user_id, cooldown_sec):
            should_reply = True
            llm_reason = "direct_reply_to_bot_cooldown_passed" if is_reply_to_bot else "at_mention_cooldown_passed"
            logger.debug("Direct reply/mention, cooldown passed chat_id=%d user_id=%d", chat_id, user_id)
        else:
            logger.debug("Cooldown blocked chat_id=%d user_id=%d", chat_id, user_id)
            # Don't burn an LLM call — toss a canned "one question a minute" quip,
            # and only once per cooldown window (no quip-spam on rapid pokes).
            if check_and_set_quip(chat_id, user_id, cooldown_sec):
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=random.choice(_COOLDOWN_QUIPS),
                        reply_to_message_id=message.message_id,
                    )
                except Exception as exc:
                    logger.debug("Cooldown quip send failed chat_id=%d: %s", chat_id, exc)
            return

    # --- 3. Frequency gate for non-bot-reply group messages ---
    else:
        if is_forward_like:
            logger.debug(
                "Skipped random reply for forward/channel post chat_id=%d user_id=%d",
                chat_id,
                user_id,
            )
            return

        age_sec = _message_age_seconds(message)
        if age_sec > _RANDOM_REPLY_MAX_AGE_SEC:
            logger.debug(
                "Skipped random reply for stale message chat_id=%d user_id=%d age_sec=%.1f max_age=%d",
                chat_id,
                user_id,
                age_sec,
                _RANDOM_REPLY_MAX_AGE_SEC,
            )
            return

        _msg_counters[chat_id] += 1
        threshold = random.randint(freq_min, freq_max)
        if _msg_counters[chat_id] >= threshold:
            _msg_counters[chat_id] = 0
            should_reply           = True
            llm_reason = f"frequency_gate_passed(threshold={threshold})"
            logger.debug("Frequency gate passed threshold=%d chat_id=%d", threshold, chat_id)

    if not should_reply:
        return

    # --- Provenance diagnostic (added 2026-08-22) ---
    # The server records only WHEN a message was processed, never its authored
    # date or edit-status. This line captures both so a future "why did the bot
    # answer a months-old message?" is explainable from one grep: whether the
    # update was an edit (edited_update / edit_date), the authored date, the age,
    # and the reply anchor. A reply to anything older than _NECROPOST_WARN_DAYS
    # is additionally flagged as NECROPOST.
    _age_days = _message_age_seconds(message) / 86400.0
    _rt = message.reply_to_message
    logger.info(
        "Reply provenance chat_id=%d msg_id=%d date=%s edit_date=%s edited_update=%s "
        "age_days=%.2f reply_to_id=%s reply_to_date=%s reply_to_from_bot=%s reason=%s",
        chat_id,
        message.message_id,
        _fmt_dt(getattr(message, "date", None)),
        _fmt_dt(getattr(message, "edit_date", None)),
        update.edited_message is not None,
        _age_days,
        (_rt.message_id if _rt else None),
        (_fmt_dt(getattr(_rt, "date", None)) if _rt else None),
        (bool(_rt.from_user and _rt.from_user.id == bot_id) if _rt else None),
        llm_reason,
    )
    if _age_days > _NECROPOST_WARN_DAYS:
        logger.warning(
            "NECROPOST? bot replying to a message aged %.1f days — chat_id=%d msg_id=%d "
            "date=%s edit_date=%s edited_update=%s reason=%s reply_to_id=%s",
            _age_days,
            chat_id,
            message.message_id,
            _fmt_dt(getattr(message, "date", None)),
            _fmt_dt(getattr(message, "edit_date", None)),
            update.edited_message is not None,
            llm_reason,
            (_rt.message_id if _rt else None),
        )

    # Update the user's profile only for messages that passed reply gating.
    if text and not history_db.is_noise(text):
        existing_summary = await history_db.get_user_summary(user_id)
        try:
            context.application.create_task(
                summarizer.update_profile(
                    chat_id=chat_id,
                    user_id=user_id,
                    username=username,
                    new_message=text,
                    existing_summary=existing_summary or "",
                )
            )
        except Exception:
            asyncio.create_task(
                summarizer.update_profile(
                    chat_id=chat_id,
                    user_id=user_id,
                    username=username,
                    new_message=text,
                    existing_summary=existing_summary or "",
                )
            )

    # Capture standing instructions the owner gives by addressing the bot
    # (reply-to-bot or @mention). The owner's words are distilled and remembered
    # globally so they steer every future reply — see ai/directives.py.
    if is_owner_trigger and message.text and message.text.strip():
        _owner_id = config.owner.user_id
        _owner_msg = message.text.strip()
        _existing_directives = await owner_directives_db.get_directives(_owner_id)
        try:
            context.application.create_task(
                directives_ai.update_directives(_owner_id, _owner_msg, _existing_directives)
            )
        except Exception:
            asyncio.create_task(
                directives_ai.update_directives(_owner_id, _owner_msg, _existing_directives)
            )

    # --- Fire the LLM call ---
    # The typing indicator is cosmetic: a transient network timeout here must NOT
    # abort a reply we've already decided to send (recluse's TG egress is flaky and
    # send_chat_action has crashed the whole handler on a blip — see 2026-06-03).
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception as exc:
        logger.debug("send_chat_action failed (non-fatal) chat_id=%d: %s", chat_id, exc)

    logger.info(
        "LLM request mode=chat chat_id=%d user_id=%d reason=%s type=%s channel_sender=%s forward_like=%s",
        chat_id,
        user_id,
        llm_reason or "unknown",
        "voice" if message.voice else "photo" if message.photo else "text",
        is_channel_sender,
        is_forward_like,
    )
    await metrics_db.increment_chat_metric(chat_id, "chat_llm_requests")

    # If the selected message is a photo, describe it now (post-frequency gating).
    # Only the image + a neutral describe prompt go to the vision model — the
    # user's text and the persona stay out of it, so it never refuses. The
    # description is folded into `text`, and the TEXT model composes the reply.
    if photo_file_id:
        try:
            image_base64 = await get_image_base64(context.bot, photo_file_id)
            desc_messages = [build_vision_message(
                image_base64=image_base64,
                prompt=_VISION_DESCRIBE_PROMPT,
            )]
            _description = await vision_completion(desc_messages)
            text = (f"{text}\n[на изображении: {_description}]" if text
                    else f"[пользователь прислал изображение: {_description}]")
            logger.debug("Vision description chat_id=%d user_id=%d", chat_id, user_id)
        except Exception as exc:
            logger.error("Vision failed chat_id=%d: %s", chat_id, exc)
            return

    try:
        reply = await get_reply(
            chat_id=chat_id,
            user_id=user_id,
            username=username,
            user_text=text,
            toxicity_level=toxicity,
            lang=lang,
            extra_context=extra_context,
            mode=BotMode.CHAT,
            is_owner=from_owner,
            bot_username=getattr(context.bot, "username", None),
        )
    except Exception as exc:
        logger.error("get_reply failed chat_id=%d: %s", chat_id, exc)
        reply = get_text("error_generic", lang)

    # Use explicit send_message with reply_to_message_id instead of
    # message.reply_text — if the triggering message was deleted before
    # this point (e.g. by a /toxic or /explain handler), reply_text silently
    # drops the reply_to_message_id and sends to chat without threading.
    # Send as Telegram HTML so <b>/<i>/<code>/<pre> tags from the prompt
    # render properly; fall back to plain text if the model produces
    # tag-like text that Telegram cannot parse.
    #
    # ALL replies thread to the message that triggered them — including
    # random frequency-gate replies. Necroposting is already prevented by
    # the _RANDOM_REPLY_MAX_AGE_SEC age gate above (random replies only fire
    # on messages younger than 30s), so threading reads as a timely reply,
    # not as the bot answering an "old" message.
    reply_to = message.message_id

    async def _deliver(**kwargs):
        # Retry once on a transient network timeout — recluse's TG egress is flaky,
        # and losing the actual reply to a one-off blip is what reads as "ignored me".
        try:
            return await context.bot.send_message(
                chat_id=chat_id, reply_to_message_id=reply_to, **kwargs)
        except (TimedOut, NetworkError) as exc:
            logger.warning("send_message timed out chat_id=%d — retrying once: %s", chat_id, exc)
            await asyncio.sleep(1.5)
            return await context.bot.send_message(
                chat_id=chat_id, reply_to_message_id=reply_to, **kwargs)

    try:
        await _deliver(text=render_for_telegram(reply), parse_mode=ParseMode.HTML)
    except BadRequest as exc:
        if "parse" in str(exc).lower() or "entity" in str(exc).lower():
            logger.warning(
                "HTML parse failed chat_id=%d — retrying as plain text: %s",
                chat_id, exc,
            )
            await _deliver(text=strip_to_plain(reply))
        else:
            raise
    await metrics_db.increment_chat_metric(chat_id, "chat_replies_sent")
