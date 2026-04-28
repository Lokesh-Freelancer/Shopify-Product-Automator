"""
Shopify Automator Pro V1.0 - Shared Utilities
==============================================
Contains general helper functions and logging setup.
"""

import logging
import sys
import os
import re
import pandas as pd
from datetime import datetime
from config.settings import LOG_DIR

def setup_logger(name, log_filename, level=logging.INFO):
    """Sets up a categorized logger with both file and stream handlers."""
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    
    # File Handler
    file_handler = logging.FileHandler(LOG_DIR / log_filename, encoding='utf-8')
    file_handler.setFormatter(formatter)
    
    # Stream Handler (Stdout)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    
    logger = logging.getLogger(name)
    logger.setLevel(level)
    
    # Add handlers if not already present
    if not logger.handlers:
        logger.addHandler(file_handler)
        logger.addHandler(stream_handler)
        
    return logger

# Initialize Category-specific Loggers
workflow_logger = setup_logger("workflow", "workflow.log")
scraper_logger = setup_logger("scraper", "scraper.log")
api_logger = setup_logger("api", "api.log")
error_logger = setup_logger("error", "errors.log", level=logging.ERROR)

def safe_str(v):
    """Safely converts input to string and strips whitespace, handling NaNs."""
    if pd.isna(v): return ""
    return str(v).strip()

def handleize(text):
    """Converts a string into a URL-friendly Shopify handle."""
    return re.sub(r'[^a-z0-9]+', '-', safe_str(text).lower()).strip('-')

def get_timestamp():
    """Returns a formatted timestamp for filenames."""
    return datetime.now().strftime("%Y%m%d_%H%M%S")
