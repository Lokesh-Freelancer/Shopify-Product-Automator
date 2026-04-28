"""
Shopify Automator Pro V1.0 - Premium Auto-Cleanup System
=======================================================
Deletes sync-related files from data/uploads/ and data/processed/
based on Toggle, Frequency (Daily/Weekly/Monthly), and Retention Days.
"""

import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import set_key
from config.settings import DATA_DIR, BASE_DIR, config
from utils.helpers import workflow_logger

def run_auto_cleanup(force=False):
    """
    Advanced Scheduled Cleanup: 
    Checks Frequency, Time, Day, and Date before running maintenance.
    Ensures maintenance only triggers once per scheduled window.
    """
    try:
        # 1. Refresh Configuration from .env
        config.reload()
        
        # 2. Safety Check: Is Cleanup Enabled?
        enabled = config.get("CLEANUP_ENABLED", True)
        if not enabled and not force:
            return

        # 3. Get Scheduling Parameters
        frequency = config.get("CLEANUP_FREQUENCY", "Weekly")
        scheduled_time_str = config.get("CLEANUP_TIME", "02:00") # HH:MM
        scheduled_day = config.get("CLEANUP_DAY", "Sunday")   # Monday-Sunday
        scheduled_date = int(config.get("CLEANUP_DATE", 1))   # 1-31
        
        last_run_str = config.get("LAST_CLEANUP_DATE", "")
        now = datetime.now()
        current_time_str = now.strftime("%H:%M")
        
        should_run = False
        
        # Force override for manual testing
        if force:
            should_run = True
        else:
            # Check if we already ran TODAY
            last_run_date = None
            if last_run_str:
                try:
                    last_run_date = datetime.fromisoformat(last_run_str).date()
                except:
                    last_run_date = None

            # Only proceed if we haven't run today yet
            if last_run_date is None or last_run_date < now.date():
                
                # Check Time Window (Wait until or after the scheduled time)
                if current_time_str >= scheduled_time_str:
                    
                    if frequency == "Daily":
                        should_run = True
                        
                    elif frequency == "Weekly":
                        if now.strftime("%A") == scheduled_day:
                            should_run = True
                            
                    elif frequency == "Monthly":
                        if now.day == scheduled_date:
                            should_run = True
        
        if not should_run:
            return

        # 4. Perform Deletion Strategy (Auto-calculated based on frequency)
        if frequency == "Daily":
            cleanup_days = 1  # Keep last 2 days for safety
        elif frequency == "Weekly":
            cleanup_days = 7
        elif frequency == "Monthly":
            cleanup_days = 30
        else:
            cleanup_days = config.get("CLEANUP_DAYS", 7) # Fallback

        max_age_seconds = cleanup_days * 24 * 60 * 60
        now_ts = time.time()
        
        folders_to_clean = [
            DATA_DIR / "uploads",
            DATA_DIR / "processed"
        ]
        
        deleted_count = 0
        total_freed_bytes = 0
        
        for folder in folders_to_clean:
            if not folder.exists(): continue
                
            for filename in os.listdir(str(folder)):
                file_path = folder / filename
                if not os.path.isfile(str(file_path)): continue
                
                # IMPORTANT: Never delete the system's core template or critical jsons
                if filename in ["Shopify-Products.csv", "sku_images.json"]:
                    continue
                
                # Check file age (Modification Time)
                file_age = now_ts - os.path.getmtime(str(file_path))
                
                if file_age > max_age_seconds:
                    try:
                        file_size = os.path.getsize(str(file_path))
                        os.remove(str(file_path))
                        deleted_count += 1
                        total_freed_bytes += file_size
                    except Exception as fe:
                        workflow_logger.error(f"🧹 [CLEANUP ERROR] Could not delete {filename}: {fe}")

        # 5. Update Maintenance Log & Timestamp
        env_path = BASE_DIR / ".env"
        set_key(str(env_path), "LAST_CLEANUP_DATE", now.isoformat())
        
        if deleted_count > 0:
            freed_mb = round(total_freed_bytes / (1024 * 1024), 2)
            workflow_logger.info(f"🧹 [CLEANUP] Scheduled maintenance completed ({frequency} @ {scheduled_time_str}). Removed {deleted_count} files ({freed_mb} MB).")
            print(f"[{now.strftime('%H:%M:%S')}] Cleanup: Cycle complete ({frequency}). Freed {freed_mb} MB.")
        else:
            workflow_logger.info(f"🧹 [CLEANUP] Routine check performed. No legacy files (> {cleanup_days} days) found.")
            print(f"[{now.strftime('%H:%M:%S')}] Cleanup: Ran check, no files to remove.")
            
    except Exception as e:
        workflow_logger.warning(f"🧹 [CLEANUP] Maintenance task failed: {e}")
        print(f"[CLEANUP ERROR] {e}")

if __name__ == "__main__":
    # Internal test run with forced override
    print("Running Manual Cleanup Test...")
    run_auto_cleanup(force=True)
