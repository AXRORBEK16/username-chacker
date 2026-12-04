import asyncio
import itertools
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import aiohttp
from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from bs4 import BeautifulSoup

import os

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable o'rnatilmagan!")

# Bloklanish va rate-limit oldini olish uchun ehtiyotkor limitlar
MAX_CONCURRENT_REQUESTS = 6
REQUEST_DELAY = 0.12  # har bir so'rov orasida qisqa tanaffus
PROGRESS_UPDATE_EVERY = 25

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}

VOWELS = set("aeiou")
CONSONANTS = set("bcdfghjklmnpqrstvwxyz")
COMMON_ROOTS = [
    "uz", "vip", "pro", "neo", "dev", "top", "max", "lux", "x", "go",
    "ai", "pay", "hub", "lab", "zone", "star", "king", "real", "gold", "fast"
]


class ScanStates(StatesGroup):
    waiting_rare_length = State()
    waiting_rare_prefix = State()
    waiting_num_base = State()


@dataclass
class ScanJob:
    chat_id: int
    mode: str
    candidates: List[str]
    index: int = 0
    checked: int = 0
    found: int = 0
    paused: bool = False
    stopped: bool = False
    control_event: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self):
        self.control_event.set()


jobs: Dict[int, ScanJob] = {}
router = Router()


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="✨ Noyob qidiruv"),
                KeyboardButton(text="🔢 Raqamli (0–999 / 00 / 000)"),
            ],
            [
                KeyboardButton(text="⏸ Pause"),
                KeyboardButton(text="▶️ Resume"),
                KeyboardButton(text="⏹ Stop"),
            ],
        ],
        resize_keyboard=True,
    )


def inline_control_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⏸ Pause", callback_data="scan:pause"),
                InlineKeyboardButton(text="▶️ Resume", callback_data="scan:resume"),
                InlineKeyboardButton(text="⏹ Stop", callback_data="scan:stop"),
            ]
        ]
    )


def rarity_mode_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔤 O'qimli (unli+undosh)", callback_data="rare:pronounceable")],
            [InlineKeyboardButton(text="💎 Naqshli / ildizli (noyob)", callback_data="rare:patterned")],
            [InlineKeyboardButton(text="🧹 Faqat chiziqsiz (_ yo'q)", callback_data="rare:no_underscore")],
        ]
    )


def is_valid_tg_username(uname: str) -> bool:
    if len(uname) < 5 or len(uname) > 32:
        return False
    if not re.match(r"^[a-z][a-z0-9_]*[a-z0-9]$", uname):
        return False
    if "__" in uname:
        return False
    return True


def is_pronounceable(word: str) -> bool:
    letters = [c for c in word if c.isalpha()]
    if len(letters) < 3:
        return False
    v_count = sum(1 for c in letters if c in VOWELS)
    c_count = sum(1 for c in letters if c in CONSONANTS)
    if v_count == 0 or c_count == 0:
        return False
    # Ketma-ket 3 ta bir xil belgi bo'lmasin
    if re.search(r"(.)\1\1", word):
        return False
    return True


def is_patterned_rare(word: str) -> bool:
    # Takrorlanuvchi bo'g'in/belgi, simmetriya yoki mashhur ildiz
    if any(word.startswith(r) or word.endswith(r) for r in COMMON_ROOTS if len(r) < len(word)):
        return True
    if re.search(r"(.)\1", word) and len(set(word)) <= 3:
        return True
    if len(word) >= 4 and word[:2] == word[-2:]:
        return True
    return False


def generate_rare_candidates(total_len: int, prefix: str, mode: str, limit: int = 4000) -> List[str]:
    clean_prefix = re.sub(r"[^a-z0-9_]", "", prefix.strip().lstrip("@").lower())
    if len(clean_prefix) >= total_len:
        return []

    rem_len = total_len - len(clean_prefix)
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789_" if mode != "no_underscore" else "abcdefghijklmnopqrstuvwxyz0123456789"
    results: List[str] = []

    for tup in itertools.product(alphabet, repeat=rem_len):
        cand = clean_prefix + "".join(tup)
        if not is_valid_tg_username(cand):
            continue

        if mode == "pronounceable" and not is_pronounceable(cand):
            continue
        if mode == "patterned" and not is_patterned_rare(cand):
            continue
        if mode == "no_underscore" and "_" in cand:
            continue

        results.append(cand)
        if len(results) >= limit:
            break

    return results


def generate_numeric_variants(base: str) -> List[str]:
    clean_base = re.sub(r"[^a-z0-9_]", "", base.strip().lstrip("@").lower())
    if not clean_base:
        return []

    variants: List[str] = []
    seen = set()

    def add_candidate(suffix: str):
        full = f"{clean_base}{suffix}"
        if full not in seen and is_valid_tg_username(full):
            seen.add(full)
            variants.append(full)

    # 1) 1 .. 999
    for n in range(1, 1000):
        add_candidate(str(n))

    # 2) 00 .. 99
    for n in range(0, 100):
        add_candidate(f"{n:02d}")

    # 3) 000 .. 999
    for n in range(0, 1000):
        add_candidate(f"{n:03d}")

    return variants


async def check_available_only(
    session: aiohttp.ClientSession,
    semaphore: asyncio.Semaphore,
    uname: str,
) -> Optional[str]:
    """
    Faqat mavjud (AVAILABLE yoki FRAGMENT) bo'lsa formatlangan matn qaytaradi.
    Band yoki mavjud bo'lmasa None qaytaradi.
    """
    async with semaphore:
        await asyncio.sleep(REQUEST_DELAY)

        # 1. Fragment tekshiruvi
        frag_url = f"https://fragment.com/username/{uname}"
        try:
            async with session.get(frag_url, timeout=10) as resp:
                if resp.status == 200:
                    html = await resp.text()
                    soup = BeautifulSoup(html, "html.parser")
                    status_tag = soup.find("span", class_="tm-section-header-status")
                    if status_tag:
                        status_text = status_tag.get_text(strip=True)
                        return f"💎 @{uname} — Fragment ({status_text})\n{frag_url}"
        except Exception:
            pass

        # 2. t.me tekshiruvi
        tme_url = f"https://t.me/{uname}"
        try:
            async with session.get(tme_url, timeout=10) as resp:
                if resp.status == 429:
                    await asyncio.sleep(5)
                    return None
                html = await resp.text()
                soup = BeautifulSoup(html, "html.parser")
                title_tag = soup.find("div", class_="tgme_page_title")
                extra_tag = soup.find("div", class_="tgme_page_extra")

                # Band bo'lsa tashlab ketamiz
                if title_tag and extra_tag:
                    return None

                return f"✅ @{uname}"
        except Exception:
            return None


def stats_text(job: ScanJob, status_label: str) -> str:
    total = len(job.candidates)
    return (
        f"📊 <b>Holat:</b> {status_label}\n"
        f"🔎 <b>Tekshirildi (checked):</b> {job.checked} / {total}\n"
        f"🎯 <b>Topildi (mavjud):</b> {job.found}"
    )


async def run_scan(bot: Bot, job: ScanJob):
    status_msg = await bot.send_message(
        job.chat_id,
        stats_text(job, "Ishlamoqda..."),
        reply_markup=inline_control_kb(),
        parse_mode="HTML",
    )

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    async with aiohttp.ClientSession(headers=HEADERS) as session:
        while job.index < len(job.candidates):
            if job.stopped:
                break

            if job.paused:
                try:
                    await status_msg.edit_text(
                        stats_text(job, "⏸ Pauzada (Resume bosing)"),
                        reply_markup=inline_control_kb(),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                await job.control_event.wait()
                if job.stopped:
                    break
                try:
                    await status_msg.edit_text(
                        stats_text(job, "▶️ Davom etmoqda..."),
                        reply_markup=inline_control_kb(),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

            batch = job.candidates[job.index : job.index + PROGRESS_UPDATE_EVERY]
            tasks = [check_available_only(session, semaphore, u) for u in batch]
            batch_results = await asyncio.gather(*tasks)

            found_lines = [line for line in batch_results if line]
            job.index += len(batch)
            job.checked += len(batch)

            if found_lines:
                job.found += len(found_lines)
                await bot.send_message(
                    job.chat_id,
                    "\n".join(found_lines),
                    disable_web_page_preview=True,
                )

            final_flag = job.stopped
            if final_flag:
                break

            try:
                await status_msg.edit_text(
                    stats_text(job, "Ishlamoqda..."),
                    reply_markup=inline_control_kb(),
                    parse_mode="HTML",
                )
            except Exception:
                pass

    end_label = "⏹ To'xtatildi" if job.stopped else "✅ Yakunlandi"
    try:
        await status_msg.edit_text(
            stats_text(job, end_label),
            parse_mode="HTML",
        )
    except Exception:
        pass

    jobs.pop(job.chat_id, None)


async def start_new_job(bot: Bot, chat_id: int, mode: str, candidates: List[str]):
    existing = jobs.get(chat_id)
    if existing and not existing.stopped:
        existing.stopped = True
        existing.control_event.set()
        await asyncio.sleep(0.2)

    if not candidates:
        await bot.send_message(
            chat_id,
            "⚠️ Ushbu parametrlar bo'yicha yaroqli username kombinatsiyalari topilmadi.",
            reply_markup=main_keyboard(),
        )
        return

    job = ScanJob(chat_id=chat_id, mode=mode, candidates=candidates)
    jobs[chat_id] = job
    asyncio.create_task(run_scan(bot, job))


@router.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "👋 <b>Username Qidiruvchi Bot</b>\n\n"
        "Faqat <b>mavjud</b> usernamelarni ko'rsatadi.\n"
        "• <b>Noyob qidiruv:</b> uzunlik + prefiks + noyoblik filtri\n"
        "• <b>Raqamli (0–999 / 00 / 000):</b> matn kiriting, raqamli variantlarni tekshiradi\n"
        "• To'xtatish uchun <b>Stop</b> yoki <code>/break</code> bosing.",
        reply_markup=main_keyboard(),
        parse_mode="HTML",
    )


@router.message(Command("break"))
@router.message(F.text == "⏹ Stop")
async def cmd_stop(message: types.Message):
    job = jobs.get(message.chat_id)
    if not job:
        await message.answer("ℹ️ Hozir faol qidiruv yo'q.", reply_markup=main_keyboard())
        return
    job.stopped = True
    job.control_event.set()
    await message.answer("⏹ Qidiruv to'xtatildi.", reply_markup=main_keyboard())


@router.message(F.text == "⏸ Pause")
async def cmd_pause(message: types.Message):
    job = jobs.get(message.chat_id)
    if not job:
        await message.answer("ℹ️ Hozir faol qidiruv yo'q.", reply_markup=main_keyboard())
        return
    job.paused = True
    job.control_event.clear()
    await message.answer("⏸ Qidiruv pauzaga qo'yildi. Davom ettirish uchun <b>Resume</b> bosing.", reply_markup=main_keyboard(), parse_mode="HTML")


@router.message(F.text == "▶️ Resume")
async def cmd_resume(message: types.Message):
    job = jobs.get(message.chat_id)
    if not job:
        await message.answer("ℹ️ Pauzada turgan qidiruv topilmadi.", reply_markup=main_keyboard())
        return
    job.paused = False
    job.control_event.set()
    await message.answer("▶️ Qidiruv davom etmoqda.", reply_markup=main_keyboard())


@router.callback_query(F.data.startswith("scan:"))
async def cb_scan_control(callback: types.CallbackQuery):
    action = callback.data.split(":", 1)[1]
    job = jobs.get(callback.message.chat.id)
    if not job:
        await callback.answer("Faol jarayon topilmadi.", show_alert=False)
        return

    if action == "pause":
        job.paused = True
        job.control_event.clear()
        await callback.answer("Pauza")
    elif action == "resume":
        job.paused = False
        job.control_event.set()
        await callback.answer("Davom etmoqda")
    elif action == "stop":
        job.stopped = True
        job.control_event.set()
        await callback.answer("To'xtatildi")


# --- 1) Noyob qidiruv oqimi ---
@router.message(F.text == "✨ Noyob qidiruv")
async def start_rare_flow(message: types.Message, state: FSMContext):
    await state.set_state(ScanStates.waiting_rare_length)
    await message.answer(
        "Jami username uzunligini kiriting (masalan: <code>5</code>, <code>6</code> yoki <code>7</code>):",
        parse_mode="HTML",
    )


@router.message(ScanStates.waiting_rare_length)
async def got_rare_length(message: types.Message, state: FSMContext):
    txt = (message.text or "").strip()
    if not txt.isdigit() or not (5 <= int(txt) <= 12):
        await message.answer("5 dan 12 gacha son kiriting (masalan: <code>6</code>):", parse_mode="HTML")
        return
    await state.update_data(total_len=int(txt))
    await state.set_state(ScanStates.waiting_rare_prefix)
    await message.answer(
        "Boshlanish qismini (prefiks) kiriting (masalan: <code>uz_</code> yoki bo'sh qoldirish uchun <code>-</code> yozing):",
        parse_mode="HTML",
    )


@router.message(ScanStates.waiting_rare_prefix)
async def got_rare_prefix(message: types.Message, state: FSMContext):
    raw = (message.text or "").strip()
    prefix = "" if raw == "-" else raw
    await state.update_data(prefix=prefix)
    await state.set_state(None)
    await message.answer(
        "Noyoblik rejimini tanlang:",
        reply_markup=rarity_mode_kb(),
    )


@router.callback_query(F.data.startswith("rare:"))
async def got_rare_mode(callback: types.CallbackQuery, state: FSMContext):
    mode = callback.data.split(":", 1)[1]
    data = await state.get_data()
    total_len = data.get("total_len", 6)
    prefix = data.get("prefix", "")

    await callback.answer("Generatsiya qilinmoqda...")
    candidates = generate_rare_candidates(total_len=total_len, prefix=prefix, mode=mode, limit=4000)
    await start_new_job(callback.bot, callback.message.chat.id, f"rare:{mode}", candidates)


# --- 2) Raqamli ketma-ketlik oqimi (0-999, 00-99, 000-999) ---
@router.message(F.text == "🔢 Raqamli (0–999 / 00 / 000)")
async def start_numeric_flow(message: types.Message, state: FSMContext):
    await state.set_state(ScanStates.waiting_num_base)
    await message.answer(
        "Asosiy matnni kiriting (masalan: <code>vip_</code>).\n"
        "Bot <code>1..999</code>, <code>00..99</code> va <code>000..999</code> ko'rinishlarini tekshiradi.",
        parse_mode="HTML",
    )


@router.message(ScanStates.waiting_num_base)
async def got_num_base(message: types.Message, state: FSMContext):
    base = (message.text or "").strip()
    await state.clear()
    candidates = generate_numeric_variants(base)
    await start_new_job(message.bot, message.chat.id, "numeric", candidates)


import os
from aiohttp import web


async def health_handler(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def start_web_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    return runner


async def main():
    token = (os.getenv("BOT_TOKEN") or BOT_TOKEN).strip()
    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(router)

    runner = await start_web_server()
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
