"""
Shopify Automator Pro V1.0 - Global Settings
============================================
Handles environment variables, directory paths, and global configurations.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# -----------------------------------------------------------------------------
# ENVIRONMENT & PATH CONFIGURATION
# -----------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent

# Search for .env in potential locations (V2 root or Main-Files root)
possible_env_paths = [
    BASE_DIR / ".env",         # Local V2 .env (Priority)
    BASE_DIR.parent / ".env",  # Parent .env (Fallback)
    Path.cwd() / ".env"
]

env_loaded = False
for env_path in possible_env_paths:
    if env_path.exists():
        load_dotenv(str(env_path), override=True)
        env_loaded = True
        break

if not env_loaded:
    # Fallback to standard search if specific paths fail
    load_dotenv(override=True)

# -----------------------------------------------------------------------------
# CONFIGURATION MANAGER (v1.0)
# -----------------------------------------------------------------------------
class ConfigManager:
    def __init__(self):
        self.env_path = BASE_DIR / ".env"
        self.reload()

    def reload(self):
        """Force reloads the .env file to pick up dashboard changes."""
        load_dotenv(str(self.env_path), override=True)

    def get(self, key, default=None):
        """Fetches a configuration value with an optional default."""
        val = os.getenv(key)
        if val is None:
            return default
        
        # Smart Type Casting
        if val.isdigit(): return int(val)
        if val.lower() in ['true', 'false']: return val.lower() == 'true'
        try: return float(val)
        except ValueError: return val

# Initialize Global Instance
config = ConfigManager()

# -----------------------------------------------------------------------------
# DIRECTORY PATHS
# -----------------------------------------------------------------------------
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
CACHE_DIR = DATA_DIR / "cache"

# Ensure essential directories exist
for folder in [DATA_DIR, LOG_DIR, CACHE_DIR, DATA_DIR / "uploads", DATA_DIR / "processed"]:
    folder.mkdir(parents=True, exist_ok=True)

# -----------------------------------------------------------------------------
# FILE PATHS
# -----------------------------------------------------------------------------
CACHE_FILE = CACHE_DIR / "sku_images.json"
TEMPLATE_FILE = BASE_DIR / "Shopify-Products.csv"

# -----------------------------------------------------------------------------
# API & SCRAPER CONFIG (Refactored to dynamic)
# -----------------------------------------------------------------------------
def get_scraper_settings():
    """Helper for legacy consumers"""
    return {
        'max_concurrent': config.get("SCRAPER_MAX_CONCURRENT", 7),
        'wait_time': config.get("SCRAPER_WAIT_TIME", 5.0),
        'timeout': config.get("SCRAPER_TIMEOUT", 90000)
    }

# Shopify Credentials
SHOPIFY_STORE_URL = config.get("SHOPIFY_STORE_URL")
SHOPIFY_ACCESS_TOKEN = config.get("SHOPIFY_ACCESS_TOKEN")
SECRET_KEY = config.get("SECRET_KEY", "dev-key-123")

# Yorkwall Credentials
YORKWALL_USERNAME = config.get("YORKWALL_USERNAME")
YORKWALL_PASSWORD = config.get("YORKWALL_PASSWORD")

# Performance Defaults
SCRAPER_MAX_CONCURRENT = config.get("SCRAPER_MAX_CONCURRENT", 7)
SCRAPER_WAIT_TIME = config.get("SCRAPER_WAIT_TIME", 5.0)
SCRAPER_TIMEOUT = config.get("SCRAPER_TIMEOUT", 90000)

SHOPIFY_RATE_LIMIT = 2 
SHOPIFY_BURST_LIMIT = 40 

# Automation Defaults
DEFAULT_INVENTORY = config.get("DEFAULT_INVENTORY", 100)
DEFAULT_STATUS = config.get("DEFAULT_STATUS", "Active")
DEFAULT_VENDOR = config.get("DEFAULT_VENDOR", "Global Supply Corp")
DEFAULT_PRODUCT_TYPE = config.get("DEFAULT_PRODUCT_TYPE", "Wallpaper")
CLEANUP_DAYS = config.get("CLEANUP_DAYS", 7) 
CLEANUP_ENABLED = config.get("CLEANUP_ENABLED", True) # Auto-Cleanup Toggle
CLEANUP_FREQUENCY = config.get("CLEANUP_FREQUENCY", "Weekly") # Daily, Weekly, Monthly
CLEANUP_TIME = config.get("CLEANUP_TIME", "02:00") # Start Time (HH:MM)
CLEANUP_DAY = config.get("CLEANUP_DAY", "Sunday") # For Weekly (Monday-Sunday)
CLEANUP_DATE = config.get("CLEANUP_DATE", 1) # For Monthly (1-31)
LAST_CLEANUP_DATE = config.get("LAST_CLEANUP_DATE", "") # Tracking for frequency logic

# Email Notification Settings
SMTP_HOST = config.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = config.get("SMTP_PORT", 587)
SMTP_USER = config.get("SMTP_USER", "")
SMTP_PASS = config.get("SMTP_PASS", "")
NOTIFY_EMAIL = config.get("NOTIFY_EMAIL", "")
