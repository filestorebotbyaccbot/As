import os
import re
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, Message
from database.mongo import save_show_cache, get_show_cache
from utils.pocketfm_episodes import fetch_pocketfm_show, inspect_and_download_episode

PAGE_SIZE = 15
WAITING_EP_INPUT = {}

POCKETFM_URL_RE = re.compile(r"https?://(?:www\.|m\.)?pocketfm\.com/\S+", re.I)


def build_range_keyboard(show_id: str, total_eps: int) -> InlineKeyboardMarkup:
    count = total_eps if total_eps > 0 else 15
    buttons = []
    row = []
    for start in range(1, min(count, 450) + 1, PAGE_SIZE):
        end = min(start + PAGE_SIZE - 1, count)
        row.append(
            InlineKeyboardButton(
                f"{start}-{end}",
                callback_data=f"ep_range:{show_id}:{start}:{end}",
            )
        )
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append(
        [
            InlineKeyboardButton(
                "Type Episode Number",
                callback_data=f"ep_custom:{show_id}",
            )
        ]
    )
    return InlineKeyboardMarkup(buttons)


def build_episodes_keyboard(show_id: str, start: int, end: int) -> InlineKeyboardMarkup:
    buttons = []
    row = []
    for ep in range(start, end + 1):
        row.append(
            InlineKeyboardButton(
                f"Ep {ep}",
                callback_data=f"ep_pick:{show_id}:{ep}",
            )
        )
        if len(row) == 5:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append(
        [
            InlineKeyboardButton("Back to Ranges", callback_data=f"ep_back:{show_id}"),
            InlineKeyboardButton("Type Number", callback_data=f"ep_custom:{show_id}"),
        ]
    )
    return InlineKeyboardMarkup(buttons)


@Client.on_message(filters.private & filters.command("start"))
async def start_cmd(client: Client, message: Message):
    await message.reply_text(
        "**Pocket FM Episode Fetcher & Checker Bot**\n\n"
        "स्टोरी का **Show लिंक** या **Episode लिंक** भेजें। बोट रिस्पॉन्स/प्रोटेक्शन स्टेटस दिखाएगा और यदि पब्लिक व सीधी ऑडियो फ़ाइल उपलब्ध हुई तो उसे **ऑडियो फ़ाइल** के रूप में भेज देगा।"
    )


@Client.on_message(filters.private & filters.text & ~filters.command(["start"]))
async def handle_message(client: Client, message: Message):
    user_id = message.from_user.id
    text = (message.text or "").strip()
    if not text:
        return

    if user_id in WAITING_EP_INPUT:
        show_id = WAITING_EP_INPUT.pop(user_id)
        if not text.isdigit():
            await message.reply_text("कृपया केवल एपिसोड नंबर (जैसे `1`) लिखें।")
            return
        ep_num = int(text)
        await process_episode_request(client, message.chat.id, show_id, ep_num)
        return

    match = POCKETFM_URL_RE.search(text)
    if not match:
        await message.reply_text(
            "कृपया **Pocket FM का लिंक** भेजें (उदाहरण: `https://pocketfm.com/show/...` या `https://pocketfm.com/episode/...`)।"
        )
        return

    url = match.group(0)
    status = await message.reply_text("Checking Pocket FM link & public endpoints...")

    show_data = await fetch_pocketfm_show(url)
    await save_show_cache(show_data["show_id"], show_data)
    await status.delete()

    if show_data.get("is_episode_url"):
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Check & Fetch This Episode", callback_data=f"ep_pick:{show_data['show_id']}:1")]]
        )
        caption = (
            f"**{show_data['title']}**\n\n"
            f"**Link Type:** `Direct /episode/ URL`\n"
            f"**HTTP Status:** `{show_data['http_status']}`\n"
            f"**Status / Protection:** `{show_data['protection_signal']}`\n\n"
            f"इस एपिसोड की ऑडियो/एंडपॉइंट जाँच के लिए नीचे बटन दबाएँ:"
        )
        if show_data.get("image"):
            try:
                await client.send_photo(
                    chat_id=message.chat.id,
                    photo=show_data["image"],
                    caption=caption,
                    reply_markup=kb,
                )
                return
            except Exception:
                pass
        await message.reply_text(caption, reply_markup=kb)
        return

    total_eps = show_data["total_episodes"]
    total_display = str(total_eps) if total_eps > 0 else "Not detected in public HTML"

    caption = (
        f"**{show_data['title']}**\n\n"
        f"**Total Episodes:** `{total_display}`\n"
        f"**HTTP Status:** `{show_data['http_status']}`\n"
        f"**Status / Protection:** `{show_data['protection_signal']}`\n\n"
        f"एपिसोड नंबर चुनने के लिए नीचे रेंज दबाएँ या नंबर टाइप करें (जैसे `1`):"
    )

    kb = build_range_keyboard(show_data["show_id"], total_eps)

    if show_data.get("image"):
        try:
            await client.send_photo(
                chat_id=message.chat.id,
                photo=show_data["image"],
                caption=caption,
                reply_markup=kb,
            )
            return
        except Exception:
            pass

    await message.reply_text(caption, reply_markup=kb)


async def process_episode_request(client: Client, chat_id: int, show_id: str, ep_num: int):
    status = await client.send_message(chat_id, f"Fetching Episode {ep_num}...")
    show_data = await get_show_cache(show_id)
    if not show_data:
        await status.edit_text("Show cache expired. कृपया लिंक दोबारा भेजें।")
        return

    total_eps = show_data.get("total_episodes", 0)
    if not show_data.get("is_episode_url") and total_eps > 0 and ep_num > total_eps:
        await status.edit_text(f"इस स्टोरी में कुल `{total_eps}` एपिसोड हैं। कृपया `1` से `{total_eps}` के बीच नंबर चुनें।")
        return

    ep_res = await inspect_and_download_episode(show_data, ep_num)

    if ep_res.get("audio_path") and os.path.exists(ep_res["audio_path"]):
        audio_file = ep_res["audio_path"]
        try:
            await status.edit_text(f"Episode {ep_num} audio मिला — Telegram पर भेजा जा रहा है...")
            ep_caption = (
                f"**{show_data.get('title', 'Pocket FM')}**\n"
                f"**Episode:** `{ep_num}`\n"
                f"**Title:** {ep_res['title']}"
            )
            await client.send_audio(
                chat_id=chat_id,
                audio=audio_file,
                title=f"{show_data.get('title', 'Pocket FM')} - Ep {ep_num}",
                performer="Pocket FM",
                caption=ep_caption,
            )
            await status.delete()
        finally:
            if os.path.exists(audio_file):
                os.remove(audio_file)
        return

    free_label = (
        "Free (Public Flag)"
        if ep_res["is_free"] is True
        else "Locked / Paid Flag"
        if ep_res["is_free"] is False
        else "Not Exposed in Public JSON"
    )
    lines = [
        f"**{show_data.get('title', 'Pocket FM')} — Episode {ep_num}**",
        f"**Title:** {ep_res['title']}",
        f"**Access Flag:** `{free_label}`",
        f"**Endpoint Response:** `{ep_res['probe_status']}`",
    ]
    if ep_res.get("content_type"):
        lines.append(f"**Content-Type:** `{ep_res['content_type']}`")
    if ep_res.get("audio_error"):
        lines.append(f"**Audio Note:** `{ep_res['audio_error']}`")
    lines.append("\n*नोट: यदि ऑडियो फाइल पब्लिक और सीधे उपलब्ध नहीं है (जैसे टोकन/स्ट्रीम/पेड/प्रोटेक्टेड है), तो बोट ऑडियो फाइल नहीं भेज पाएगा।*")

    await status.edit_text("\n".join(lines))


@Client.on_callback_query(filters.regex(r"^ep_range:"))
async def cb_ep_range(client: Client, query: CallbackQuery):
    _, show_id, start_s, end_s = query.data.split(":")
    kb = build_episodes_keyboard(show_id, int(start_s), int(end_s))
    await query.message.edit_reply_markup(reply_markup=kb)
    await query.answer()


@Client.on_callback_query(filters.regex(r"^ep_back:"))
async def cb_ep_back(client: Client, query: CallbackQuery):
    _, show_id = query.data.split(":")
    show_data = await get_show_cache(show_id)
    total = show_data.get("total_episodes", 15) if show_data else 15
    kb = build_range_keyboard(show_id, total)
    await query.message.edit_reply_markup(reply_markup=kb)
    await query.answer()


@Client.on_callback_query(filters.regex(r"^ep_custom:"))
async def cb_ep_custom(client: Client, query: CallbackQuery):
    _, show_id = query.data.split(":")
    WAITING_EP_INPUT[query.from_user.id] = show_id
    await query.message.reply_text("एपिसोड नंबर टाइप करें (जैसे `1`):")
    await query.answer()


@Client.on_callback_query(filters.regex(r"^ep_pick:"))
async def cb_ep_pick(client: Client, query: CallbackQuery):
    _, show_id, ep_s = query.data.split(":")
    ep_num = int(ep_s)
    await query.answer(f"Checking Episode {ep_num}...")
    await process_episode_request(client, query.message.chat.id, show_id, ep_num)
