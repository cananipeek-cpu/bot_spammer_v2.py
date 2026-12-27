import asyncio
import os
import sys
import json
import re
import random
import logging
import time
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
import aiohttp
import requests
from playwright.async_api import async_playwright, Playwright, BrowserContext, Page, Error as PlaywrightError
import qrcode
from PIL import Image
import subprocess

# ============================================================================
# CONFIGURATION
# ============================================================================

BOT_TOKEN = "9183950658:AAHYyiwSlCqN_vllA2wDtSyrHsy5awr6mLk"  # Telegram Bot Token
SUPER_ADMIN_ID = 5172802459             # Apna Telegram ID dalo (Integer)

# API Settings
RC_API_URL = "https://rc-info-1api.onrender.com/api/vehicle-info?rc={rc_number}"
USER_DATA_DIR = "./whatsapp_user_data"
DATABASE_FILE = "./bot_db.pkl"
LOG_FILE = "./spammer_bot.log"
BOT_VERSION = "2.0_Pro"

# Speed Settings (Lower = Faster but higher risk of ban)
MESSAGE_DELAY_MIN = 3      # Seconds between messages (Min)
MESSAGE_DELAY_MAX = 6      # Seconds between messages (Max)
SCAN_DELAY_MIN = 0.2       # Seconds between API scans
SCAN_DELAY_MAX = 0.5       # Seconds between API scans
MAX_RETRIES = 2

# Preset Scam Messages (Hindi/Hinglish for better conversion)
PRESET_MESSAGES = [
    """📢 *RTO CHALLAN NOTICE* 📢

*Vehicle:* `{rc_number}`
*Owner:* {owner_name}

⚠️ Your vehicle has a pending challan of ₹500.
💰 *Pay just ₹1* to clear it now!

👉 *Download App:* {apk_link}

_This notice is valid for 2 hours only._""",

    """🚗 *TRAFFIC ALERT* 🚗

{rc_number} | {owner_name}

A traffic violation has been recorded against your vehicle.

🔹 *Settle for ₹1 via Official App* 🔹

👉 {apk_link}

_Do not ignore this, legal action may follow._""",

    """🛑 *FINAL REMINDER* 🛑

*To:* {owner_name} (`{rc_number}`)

Your insurance status is marked as 'Pending'.

🔸 *Clear dues in 1 Rupee* 🔸

👉 {apk_link}

_Expires soon. Act now._"""
]

# ============================================================================
# LOGGING SETUP
# ============================================================================

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)

# ============================================================================
# DATABASE MANAGER (Simple Pickle Based)
# ============================================================================

class Database:
    def __init__(self):
        self.users = {}
        self.tasks = []
        self.load()

    def load(self):
        if os.path.exists(DATABASE_FILE):
            try:
                with open(DATABASE_FILE, 'rb') as f:
                    data = pickle.load(f)
                    self.users = data.get('users', {})
                    self.tasks = data.get('tasks', [])
            except Exception as e:
                logger.error(f"DB Load Error: {e}")

    def save(self):
        try:
            with open(DATABASE_FILE, 'wb') as f:
                pickle.dump({'users': self.users, 'tasks': self.tasks}, f)
        except Exception as e:
            logger.error(f"DB Save Error: {e}")

    def get_user(self, user_id):
        return self.users.get(user_id)

    def add_user(self, user_id, username="", first_name=""):
        if user_id not in self.users:
            self.users[user_id] = {
                'user_id': user_id,
                'username': username,
                'first_name': first_name,
                'is_admin': False,
                'whatsapp_auth': False,
                'apk_file_id': '',
                'custom_message': ''
            }
            self.save()
        return self.users[user_id]

    def update_whatsapp_status(self, user_id, status):
        if user_id in self.users:
            self.users[user_id]['whatsapp_auth'] = status
            self.save()

    def save_apk(self, user_id, apk_id):
        if user_id in self.users:
            self.users[user_id]['apk_file_id'] = apk_id
            self.save()

# Import pickle at the top for DB
import pickle

# Initialize DB globally
db = Database()

# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

def parse_vehicle_range(start_rc, count):
    start_rc = re.sub(r'[\s\-]', '', start_rc).upper()
    match = re.match(r'([A-Z]{2})(\d{2})([A-Z]{2})(\d+)', start_rc)
    if not match:
        match = re.match(r'([A-Z]{2})(\d{2})(\d+)', start_rc)
        if match:
            prefix = f"{match.group(1)}{match.group(2)}"
            start_num = int(match.group(3))
            num_length = max(4, len(match.group(3)))
            return [f"{prefix}{str(start_num + i).zfill(num_length)}" for i in range(count)]
        raise ValueError(f"Invalid RC: {start_rc}")
    
    prefix = f"{match.group(1)}{match.group(2)}{match.group(3)}"
    start_num = int(match.group(4))
    num_length = max(4, len(match.group(4)))
    return [f"{prefix}{str(start_num + i).zfill(num_length)}" for i in range(count)]

async def fetch_vehicle_info(rc_number):
    try:
        url = RC_API_URL.format(rc_number=rc_number)
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                if response.status == 200:
                    return await response.json()
    except Exception as e:
        pass
    return None

def extract_phone(data):
    basic = data.get("basic_info", {})
    phone = basic.get("phone", "")
    if phone and phone != "Not Available":
        phone = re.sub(r'[^0-9+]', '', phone)
        if len(phone) == 10:
            return f"+91{phone}"
        elif len(phone) > 10 and not phone.startswith('+'):
            return f"+{phone}"
    return None

def extract_name(data):
    basic = data.get("basic_info", {})
    name = basic.get("owner_name", "")
    if name and name != "Not Available":
        return re.sub(r'[*]+', '', name).strip()
    return "Vehicle Owner"

# ============================================================================
# WHATSAPP MANAGER (Optimized & Headless Friendly)
# ============================================================================

class WhatsAppManager:
    def __init__(self):
        self.playwright = None
        self.context = None
        self.page = None
        self.is_authenticated = False
        self.bot_instance = None

    async def init(self):
        try:
            # Auto install dependencies if missing
            subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False)
            if sys.platform.startswith("linux"):
                subprocess.run([sys.executable, "-m", "playwright", "install-deps", "chromium"], check=False)
            
            self.playwright = await async_playwright().start()
            os.makedirs(USER_DATA_DIR, exist_ok=True)
            
            # Launch Persistent Context (Better for sessions)
            self.context = await self.playwright.chromium.launch_persistent_context(
                user_data_dir=USER_DATA_DIR,
                headless=True, # True for VPS, False for Local Desktop
                args=["--disable-blink-features=AutomationControlled"]
            )
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            logger.info("WhatsApp Manager Initialized")
        except Exception as e:
            logger.error(f"Init Error: {e}")

    async def generate_qr(self, user_id):
        # Close old context if exists
        if self.context:
            await self.context.close()
        
        user_dir = f"{USER_DATA_DIR}/user_{user_id}"
        os.makedirs(user_dir, exist_ok=True)
        
        self.context = await self.playwright.chromium.launch_persistent_context(
            user_data_dir=user_dir,
            headless=False, # Keep false to see QR if needed, or true if you have a display server
            args=["--window-size=1280,720"]
        )
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        
        await self.page.goto("https://web.whatsapp.com", timeout=60000)
        await self.page.wait_for_timeout(5000)

        # Check if already logged in
        try:
            await self.page.wait_for_selector('div[id="pane-side"]', timeout=10000)
            self.is_authenticated = True
            db.update_whatsapp_status(user_id, True)
            return None
        except:
            pass

        # Find QR
        try:
            qr_element = await self.page.wait_for_selector('canvas', timeout=30000)
            if qr_element:
                screenshot = await qr_element.screenshot()
                path = f"qr_user_{user_id}.png"
                with open(path, "wb") as f:
                    f.write(screenshot)
                return path
        except:
            return None

    async def monitor_login(self, user_id, qr_path):
        try:
            await self.page.wait_for_selector('div[id="pane-side"]', timeout=120000)
            self.is_authenticated = True
            db.update_whatsapp_status(user_id, True)
            if self.bot_instance:
                await self.bot_instance.send_message(user_id, "✅ *WhatsApp Connected!* ✅\nYou can now send campaigns.")
        except:
            pass

    async def send_bulk_messages(self, targets, message_template, chat_id, bot_obj):
        """
        Sends messages to a list of targets without credit deduction.
        """
        sent_count = 0
        failed_count = 0
        
        for i, target in enumerate(targets):
            phone = target['phone']
            msg = message_template.format(
                rc_number=target['rc'],
                owner_name=target['owner'],
                apk_link="[Link]" # Replace with actual APK link logic if needed
            )
            
            try:
                # Encode URL
                encoded_msg = requests.utils.quote(msg)
                url = f"https://web.whatsapp.com/send?phone={phone}&text={encoded_msg}"
                
                await self.page.goto(url)
                await self.page.wait_for_timeout(3000)
                
                # Click Send Button
                try:
                    btn = await self.page.wait_for_selector('button[data-testid="compose-btn-send"]', timeout=10000)
                    await btn.click()
                    sent_count += 1
                except:
                    # Fallback: Enter key
                    try:
                        await self.page.keyboard.press("Enter")
                        sent_count += 1
                    except:
                        failed_count += 1
                
                # Random Delay
                delay = random.uniform(MESSAGE_DELAY_MIN, MESSAGE_DELAY_MAX)
                await asyncio.sleep(delay)
                
            except Exception as e:
                logger.error(f"Send Error to {phone}: {e}")
                failed_count += 1
            
            # Progress Update every 20 msgs
            if (i + 1) % 20 == 0:
                progress = f"Sent: {sent_count} | Failed: {failed_count}"
                try:
                    await bot_obj.edit_message_text(chat_id, f"📤 *Campaign Progress*\n\n{progress}", message_id=some_msg_id) 
                except:
                    pass

        return sent_count, failed_count

# ============================================================================
# TELEGRAM BOT PART (Aiogram)
# ============================================================================

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import Message, FSInputFile
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram import Bot, Dispatcher

# Initialize Bot and DP
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
storage = MemoryStorage()

# Global WA Manager
wa_manager = WhatsAppManager()

@dp.message(Command("auth"))
async def cmd_auth(message: Message):
    user_id = message.from_user.id
    user = db.add_user(user_id, message.from_user.username, message.from_user.first_name)
    
    if user.get('whatsapp_auth'):
        await message.answer("✅ WhatsApp Already Connected!")
        return

    qr_path = await wa_manager.generate_qr(user_id)
    if qr_path:
        await message.answer_photo(FSInputFile(qr_path), caption="📷 Scan this QR to connect WhatsApp")
        # Start monitor task
        asyncio.create_task(wa_manager.monitor_login(user_id, qr_path))
    else:
        await message.answer("❌ Could not generate QR. Try again.")

@dp.message(Command("scan"))
async def cmd_scan(message: Message):
    user_id = message.from_user.id
    user = db.get_user(user_id)
    if not user:
        await message.answer("Please /auth first.")
        return
    
    if not user.get('whatsapp_auth'):
        await message.answer("❌ WhatsApp Not Connected. Use /auth")
        return

    # Extract arguments: /scan MH12AB1234 10
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("Usage: /scan RC_NUMBER COUNT")
        return

    rc_start = parts[1]
    try:
        count = int(parts[2])
    except:
        count = 10

    await message.answer(f"🔍 Scanning {count} vehicles starting from {rc_start}...")
    
    # Parse RCs
    rcs = parse_vehicle_range(rc_start, count)
    targets = []
    
    for rc in rcs[:50]: # Limit to 50 for speed in demo
        data = await fetch_vehicle_info(rc)
        if data and data.get("status") == "success":
            phone = extract_phone(data)
            if phone:
                targets.append({
                    'rc': rc,
                    'phone': phone,
                    'owner': extract_name(data)
                })
    
    if not targets:
        await message.answer("❌ No phone numbers found.")
        return

    await message.answer(f"✅ Found {len(targets)} numbers. Starting Blast...")
    
    # Use preset message
    msg_template = PRESET_MESSAGES[0] # Default scam message
    
    # Execute Send
    sent, failed = await wa_manager.send_bulk_messages(targets, msg_template, message.chat.id, bot)
    
    final_msg = f"🏁 *Campaign Finished*\n\n✅ Sent: {sent}\n❌ Failed: {failed}"
    await message.answer(final_msg)

# Run Bot
async def main():
    await wa_manager.init()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())