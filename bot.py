import asyncio
import os
import re
from dataclasses import dataclass, field
from typing import Iterable

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from bs4 import BeautifulSoup

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required")

USERNAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{3,31}$")
VOWELS = set("aeiouy")


class ScanStates(StatesGroup):
    waiting_rare_prefix = State()
    waiting_rare_length = State()
    waiting_num_prefix = State()


@dataclass
class ScanJob:
    user_id: int
    mode: str
    candidates: list[str]
    rare_only: bool = False
    index: int = 0
    checked: int = 0
    found: int = 0
    paused: bool = False
    stopped: bool = False
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    resume_event: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.resume_event.set()

    def request_stop(self) -> None:
        self.stopped = True
        self.paused = False
        self.stop_event.set()
        self.resume_event.set()

    def request_pause(self) -> None:
        if not self.stopped:
            self.paused = True
            self.resume_event.clear()

    def request_resume(self) -> None:
        if not self.stopped:
            self.paused = False
            self.resume_event.set()


JOBS: dict[int, ScanJob] = {}
TASKS: dict[int, asyncio.Task] = {}


def main_kb() -> ReplyKeyboardMarkup:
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


def build_numeric_candidates(prefix: str) -> list[str]:
    clean = prefix.strip().lstrip("@").lower()
    seen: set[str] = set()
    result: list[str] = []

    items: list[str] = []
    for n in range(1, 1000):
        items.append(str(n))
    for n in range(0, 100):
        items.append(f"{n:02d}")
    for n in range(0, 1000):
        items.append(f"{n:03d}")

    for suffix in items:
        cand = f"{clean}{suffix}"
        if cand not in seen and USERNAME_RE.match(cand):
            seen.add(cand)
            result.append(cand)
    return result


def is_rare_username(name: str) -> bool:
    low = name.lower()
    if "_" in low:
        return False
    has_vowel = any(ch in VOWELS for ch in low)
    if not has_vowel:
        return False
    if re.search(r"(.)\1{2,}", low):
        return False
    return True


def build_rare_candidates(prefix: str, total_len: int) -> list[str]:
    clean = prefix.strip().lstrip("@").lower()
    if len(clean) >= total_len:
        return [clean] if USERNAME_RE.match(clean) else []

    rem = total_len - len(clean)
    if rem > 4:
        rem = 4

    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    seen: set[str] = set()
    result: list[str] = []

    def backtrack(curr: str, depth: int) -> None:
        if len(result) >= 2500:
            return
        if depth == rem:
            if curr not in seen and USERNAME_RE.match(curr) and is_rare_username(curr):
                seen.add(curr)
                result.append(curr)
            return
        for ch in alphabet:
            if len(result) >= 2500:
                return
            backtrack(curr + ch, depth + 1)

    backtrack(clean, 0)
    return result


async def check_fragment_available(session: aiohttp.ClientSession, username: str) -> bool | None:
    url = f"https://fragment.com/username/{username}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            html = await resp.text()
    except Exception:
        return None

    soup = BeautifulSoup(html, "html.parser")
    text = " ".join(soup.stripped_strings).lower()

    if "unavailable" in text or "sold" in text or "taken" in text:
        return False
    if "available" in text or "place bid" in text or "make offer" in text:
        return True
    return None


async def check_tme_available(session: aiohttp.ClientSession, username: str) -> bool | None:
    url = f"https://t.me/{username}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            html = await resp.text()
    except Exception:
        return None

    soup = BeautifulSoup(html, "html.parser")
    og_desc = soup.find("meta", property="og:description")
    desc = (og_desc.get("content", "") if og_desc else "").strip().lower()

    if "if you have telegram, you can contact" in desc or "subscribers" in desc or "members" in desc:
        return False
    if "tgme_page_title" in html and "if you have telegram" not in desc:
        return True
    return None


async def is_username_free(session: aiohttp.ClientSession, username: str) -> bool:
    frag = await check_fragment_available(session, username)
    if frag is False:
        return False

    tme = await check_tme_available(session, username)
    if tme is False:
        return False

    return frag is True and tme is True


async def run_scan_worker(bot: Bot, job: ScanJob) -> None:
    total = len(job.candidates)
    connector = aiohttp.TCPConnector(limit=10)

    try:
        async with aiohttp.ClientSession(connector=connector) as session:
            while job.index < total and not job.stopped:
                if job.stop_event.is_set():
                    job.stopped = True
                    break

                if job.paused:
                    pause_wait = asyncio.create_task(job.resume_event.wait())
                    stop_wait = asyncio.create_task(job.stop_event.wait())
                    done, pending = await asyncio.wait(
                        {pause_wait, stop_wait},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if job.stopped or job.stop_event.is_set():
                        job.stopped = True
                        break

                username = job.candidates[job.index]
                job.index += 1

                if job.stop_event.is_set() or job.stopped:
                    job.stopped = True
                    break

                free = await is_username_free(session, username)
                job.checked += 1

                if job.stop_event.is_set() or job.stopped:
                    job.stopped = True
                    break

                if free:
                    job.found += 1
                    await bot.send_message(
                        job.user_id,
                        f"💎 @{username} — Bo'sh (Available)\nhttps://fragment.com/username/{username}",
                        disable_web_page_preview=True,
                    )

                try:
                    await asyncio.wait_for(job.stop_event.wait(), timeout=0.35)
                    job.stopped = True
                    break
                except asyncio.TimeoutError:
                    pass

    except asyncio.CancelledError:
        job.stopped = True
    finally:
        status_label = "⏹ To'xtatildi" if job.stopped else "✅ Yakunlandi"
        empty_count = max(0, job.checked - job.found)
        await bot.send_message(
            job.user_id,
            f"{status_label}!\n\n"
            f"• Tekshirildi: {job.checked} / {total}\n"
            f"• Topildi (bo'sh): {job.found} ta\n"
            f"• Band / boshqa holat: {empty_count} ta",
            reply_markup=main_kb(),
        )
        JOBS.pop(job.user_id, None)
        TASKS.pop(job.user_id, None)


async def start_job(message: Message, state: FSMContext, mode: str, candidates: list[str], rare_only: bool = False) -> None:
    await state.clear()
    user_id = message.from_user.id

    old_job = JOBS.get(user_id)
    if old_job:
        old_job.request_stop()
    old_task = TASKS.get(user_id)
    if old_task and not old_task.done():
        old_task.cancel()

    if not candidates:
        await message.answer(
            "Mos keladigan username kombinatsiyasi topilmadi. Boshqa matn kiriting.",
            reply_markup=main_kb(),
        )
        return

    job = ScanJob(
        user_id=user_id,
        mode=mode,
        candidates=candidates,
        rare_only=rare_only,
    )
    JOBS[user_id] = job

    await message.answer(
        f"🔎 Qidiruv boshlandi ({mode}).\n"
        f"• Jami nomzodlar: {len(candidates)} ta\n"
        f"• Darhol to'xtatish uchun Stop yoki /break bosing.",
        reply_markup=main_kb(),
    )

    task = asyncio.create_task(run_scan_worker(message.bot, job))
    TASKS[user_id] = task


async def stop_user_job(message: Message, state: FSMContext) -> None:
    await state.clear()
    user_id = message.from_user.id
    job = JOBS.get(user_id)
    task = TASKS.get(user_id)

    if not job and (not task or task.done()):
        await message.answer("Hozir faol qidiruv yo'q.", reply_markup=main_kb())
        return

    if job:
        job.request_stop()
    if task and not task.done():
        task.cancel()


router = Dispatcher()


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Tayyor! Qidiruv turini tanlang:",
        reply_markup=main_kb(),
    )


@router.message(Command("break"))
@router.message(F.text == "⏹ Stop")
async def cmd_stop_or_break(message: Message, state: FSMContext) -> None:
    await stop_user_job(message, state)


@router.message(F.text == "⏸ Pause")
async def cmd_pause(message: Message) -> None:
    job = JOBS.get(message.from_user.id)
    if not job:
        await message.answer("Faol qidiruv topilmadi.", reply_markup=main_kb())
        return
    job.request_pause()
    await message.answer("⏸ Qidiruv vaqtincha to'xtatildi.", reply_markup=main_kb())


@router.message(F.text == "▶️ Resume")
async def cmd_resume(message: Message) -> None:
    job = JOBS.get(message.from_user.id)
    if not job:
        await message.answer("Faol qidiruv topilmadi.", reply_markup=main_kb())
        return
    if not job.paused:
        await message.answer("Qidiruv allaqachon ishlamoqda.", reply_markup=main_kb())
        return
    job.request_resume()
    await message.answer("▶️ Qidiruv davom ettirildi.", reply_markup=main_kb())


@router.message(F.text == "🔢 Raqamli (0–999 / 00 / 000)")
async def cmd_numeric_start(message: Message, state: FSMContext) -> None:
    await state.set_state(ScanStates.waiting_num_prefix)
    await message.answer(
        "Asosiy matnni kiriting (masalan: vip_).\n"
        "Bot 1..999, 00..99 va 000..999 ko'rinishlarini tekshiradi.",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(ScanStates.waiting_num_prefix)
async def process_num_prefix(message: Message, state: FSMContext) -> None:
    prefix = (message.text or "").strip()
    candidates = build_numeric_candidates(prefix)
    await start_job(
        message=message,
        state=state,
        mode=f"Raqamli ({prefix})",
        candidates=candidates,
        rare_only=False,
    )


@router.message(F.text == "✨ Noyob qidiruv")
async def cmd_rare_start(message: Message, state: FSMContext) -> None:
    await state.set_state(ScanStates.waiting_rare_prefix)
    await message.answer(
        "Noyob qidiruv uchun boshlang'ich matnni kiriting (masalan: uz atau vip):",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(ScanStates.waiting_rare_prefix)
async def process_rare_prefix(message: Message, state: FSMContext) -> None:
    prefix = (message.text or "").strip().lstrip("@").lower()
    if not prefix or not re.match(r"^[a-z0-9_]+$", prefix):
        await message.answer("Faqat lotin harflari, raqam yoki _ kiriting:")
        return
    await state.update_data(rare_prefix=prefix)
    await state.set_state(ScanStates.waiting_rare_length)
    await message.answer("Umumiy uzunlikni kiriting (masalan: 5 yoki 6):")


@router.message(ScanStates.waiting_rare_length)
async def process_rare_length(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or not (4 <= int(raw) <= 12):
        await message.answer("4 dan 12 gacha son kiriting:")
        return

    length = int(raw)
    data = await state.get_data()
    prefix = data.get("rare_prefix", "")
    candidates = build_rare_candidates(prefix, length)
    await start_job(
        message=message,
        state=state,
        mode=f"Noyob ({prefix}, len={length})",
        candidates=candidates,
        rare_only=True,
    )


async def main() -> None:
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
