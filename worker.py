"""
Shopify Automator Pro V1.0 - Background Worker
=============================================
Polls the database for pending sync jobs and executes them sequentially.
"""

import os
import sys
import time
import json
import asyncio
import pandas as pd
from datetime import datetime
from pathlib import Path
from flask import Flask
from models import db, AutomationTask, SyncJob, Notification, FailedProduct
from shopify.sync_service import SyncService
from scraper.yorkwall_scraper import YorkwallScraper
from config.settings import DATA_DIR, LOG_DIR, BASE_DIR, config
from utils.email_notifier import send_sync_email
from processors.csv_transformer import generate_shopify_formatted_csv
from utils.helpers import get_timestamp, workflow_logger
from utils.cleanup import run_auto_cleanup

# 1. Setup Temporary App Context for DB access
app = Flask(__name__)
db_path = DATA_DIR / "database.sqlite"
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path.as_posix()}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

def update_job_status(job_id, status, started=False, completed=False):
    with app.app_context():
        job = db.session.get(SyncJob, job_id)
        if job:
            job.status = status
            if started: job.started_at = datetime.now()
            if completed: job.completed_at = datetime.now()
            db.session.commit()

def check_single_instance():
    """Ensures only one worker instance runs at a time using a lock file."""
    pid_file = DATA_DIR / "worker.pid"
    if pid_file.exists():
        try:
            with open(pid_file, 'r') as f:
                content = f.read().strip()
                if not content: return
                old_pid = int(content)
            
            # If the PID is the same as the current process, it's not a conflict
            if old_pid == os.getpid():
                return
                
            # Check if old process is still alive
            try:
                os.kill(old_pid, 0) # Signal 0 doesn't kill it, just checks if exists
                
                # DEEP VERIFICATION FOR WINDOWS: PID reuse or ghosting is common.
                # Check if the process with this PID is actually a 'python' process.
                if sys.platform == 'win32':
                    import subprocess
                    task_info = subprocess.check_output(['tasklist', '/FI', f'PID eq {old_pid}', '/NH'], 
                                                        stderr=subprocess.STDOUT).decode('utf-8', 'ignore')
                    if "python" not in task_info.lower():
                        raise OSError("PID exists but doesn't belong to a python process.")

                # If we are here, a REAL worker might be running. Wait 1.5s for restarts.
                time.sleep(1.5)
                try:
                    os.kill(old_pid, 0)
                    print(f"[WARNING] Another worker is actually running (PID {old_pid}). Exiting.")
                    sys.exit(0)
                except OSError: pass # Died during wait
            except OSError:
                # Process is already dead or not python
                pass
        except Exception:
            pass
    
    with open(pid_file, 'w') as f:
        f.write(str(os.getpid()))

async def process_queue():
    check_single_instance()
    
    # 1. Cleanup Zombie Jobs (from previous ungraceful shutdown)
    with app.app_context():
        zombies = SyncJob.query.filter_by(status="Running").all()
        for z in zombies:
            z.status = "Failed"
            
        zombie_tasks = AutomationTask.query.filter_by(status="Processing").all()
        for zt in zombie_tasks:
            zt.status = "Failed"
            zt.result_summary = "System abruptly terminated during run."
            
        if zombies or zombie_tasks:
            db.session.commit()
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [INFO] Cleaned up {len(zombies)} zombie jobs and {len(zombie_tasks)} stuck tasks from previous run.")
    
    print(f"[{datetime.now().strftime('%H:%M:%S')}] [VERSION 1.0] Smart Worker started. Polling for jobs...")
    
    while True:
        with app.app_context():
            # Get the next pending job (oldest first)
            job = SyncJob.query.filter_by(status="Pending").order_by(SyncJob.created_at.asc()).first()
            
            if job:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] Found Job #{job.id} (Task {job.task_id}). Starting sync...")
                
                # 1. Mark as Running
                job.status = "Running"
                job.started_at = datetime.now()
                
                # Update task status too
                task = db.session.get(AutomationTask, job.task_id)
                if task:
                    task.status = "Processing"
                else:
                    # If task is missing (deleted during reset), abort this job
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Job #{job.id} aborted: Task {job.task_id} no longer exists.")
                    db.session.delete(job)
                    db.session.commit()
                    continue
                
                db.session.commit()
                
                # 2. Execute Sync
                try:
                    # Clear logs for this specific run
                    workflow_log = LOG_DIR / "workflow.log"
                    if workflow_log.exists():
                        open(str(workflow_log), 'w').close()

                    timestamp = get_timestamp()
                    formatted_csv = DATA_DIR / "processed" / f"shopify_formatted_{timestamp}.csv"
                    
                    if not generate_shopify_formatted_csv(Path(job.file_path), formatted_csv):
                        raise Exception("CSV Transformation failed. Please check your input file format.")
                    
                    # --- [V1.0] STRICT SMART CLEANER PHASE ---
                    try:
                        # Use robust encoding detection
                        try:
                            df = pd.read_csv(formatted_csv, encoding='utf-8')
                        except UnicodeDecodeError:
                            df = pd.read_csv(formatted_csv, encoding='latin-1')
                            
                        p_col = 'Variant Price'
                        if p_col in df.columns:
                            missing_mask = df[p_col].astype(str).str.contains('#N/A|nan|^$', case=False, na=True)
                            if missing_mask.any():
                                # 1. Find all handles that have AT LEAST one missing price
                                compromised_handles = df[missing_mask]['Handle'].unique()
                                
                                # 2. Create the strict mask dropping ALL rows for those handles
                                strict_failed_mask = df['Handle'].isin(compromised_handles)
                                failed_rows = df[strict_failed_mask].copy()
                                dropped_count = len(compromised_handles)
                                
                                workflow_logger.info(f"🧹 [SMART CLEANER] Found {dropped_count} Handles with missing prices. Initiating STRICT Product reject...")
                                
                                # 3. Ensure Header Forward-Fill for Error CSV Completeness
                                product_cols = ['Title', 'Body (HTML)', 'Vendor', 'Type', 'Tags', 'Published']
                                meta_cols = [c for c in failed_rows.columns if 'product.metafields.custom' in c]
                                all_header_cols = product_cols + meta_cols
                                existing_cols = [c for c in all_header_cols if c in failed_rows.columns]
                                if existing_cols:
                                    failed_rows[existing_cols] = failed_rows.groupby('Handle')[existing_cols].ffill()
                                    
                                # 4. Log to FailedProducts
                                with app.app_context():
                                    for _, row in failed_rows.iterrows():
                                        sku = str(row.get('Variant SKU', '')).strip()
                                        handle = row.get('Handle', '')
                                        if not sku: sku = f"UNKNOWN-{int(time.time())}"
                                        
                                        existing = FailedProduct.query.filter_by(sku=sku).first()
                                        if existing:
                                            existing.task_id = job.task_id
                                            existing.error_reason = "Invalid/Missing Price: Product strictly rejected"
                                            existing.original_data_json = json.dumps(row.fillna("").to_dict())
                                            existing.timestamp = datetime.now()
                                        else:
                                            fail_record = FailedProduct(
                                                task_id=job.task_id,
                                                sku=sku,
                                                handle=handle,
                                                error_reason="Invalid/Missing Price: Product strictly rejected",
                                                original_data_json=json.dumps(row.fillna("").to_dict())
                                            )
                                            db.session.add(fail_record)
                                    db.session.commit()
                                
                                # 5. Drop the missing rows (the entire Handles) from the main CSV execution
                                df = df[~strict_failed_mask]
                                df.to_csv(formatted_csv, index=False, encoding='utf-8')
                                workflow_logger.info(f"✅ [SMART CLEANER] Strict Rule Applied: Dropped {dropped_count} entire products from sync.")
                        else:
                            workflow_logger.warning("⚠️ [SMART CLEANER] 'Variant Price' column not found, skipping validation.")
                    except Exception as e:
                        workflow_logger.error(f"❌ [SMART CLEANER ERROR] Failed to validate CSV: {e}")

                    # --- Step 2: Run Shopify Sync with Latest Config ---
                    config.reload()
                    api_mode = config.get("API_MODE", "REST")
                    
                    if api_mode == "GRAPHQL":
                        from shopify.graphql_sync_service import GraphQLSyncService
                        service = GraphQLSyncService(task_id=job.task_id)
                    else:
                        from shopify.sync_service import SyncService
                        service = SyncService(task_id=job.task_id)
                        
                    task_stats = await service.execute_sync(str(formatted_csv))
                    
                    # 3. Double-Check Job existence before final updates (handle Reset mid-run)
                    job = db.session.get(SyncJob, job.id)
                    if not job:
                        print(f"[{datetime.now().strftime('%H:%M:%S')}] Job was deleted during sync. Aborting final DB updates.")
                        continue

                    # 4. Mark Job as Success
                    job.status = "Success"
                    job.completed_at = datetime.now()
                    
                    # --- v1.0: True Payload Calculation --- 
                    cleaner_fails = FailedProduct.query.filter_by(task_id=job.task_id).all()
                    
                    # Ensure failed_items exists in task_stats
                    if 'failed_items' not in task_stats:
                        task_stats['failed_items'] = []

                    api_failure_reasons_sets = {}
                    
                    # 1. Process existing API failures
                    for item in task_stats.get('failed_items', []):
                        reason = item.get('error', 'Unknown Error')
                        handle = item.get('handle', 'Unknown')
                        if reason not in api_failure_reasons_sets:
                            api_failure_reasons_sets[reason] = set()
                        api_failure_reasons_sets[reason].add(handle)
                            
                    # 2. Process Smart Cleaner failures and ADD them to the display list
                    # First, group them by handle so we can show the correct SKU count
                    cleaner_grouped = {}
                    for fail in cleaner_fails:
                        # Update aggregate reason sets for the global stats
                        if str(fail.error_reason) not in api_failure_reasons_sets:
                            api_failure_reasons_sets[str(fail.error_reason)] = set()
                        api_failure_reasons_sets[str(fail.error_reason)].add(fail.handle)
                        
                        if fail.handle not in cleaner_grouped:
                            # Extract original title from json
                            orig_data = json.loads(fail.original_data_json) if fail.original_data_json else {}
                            title = orig_data.get('Title')
                            if not title or str(title).lower() == 'nan':
                                title = orig_data.get('title', "Unknown Product")
                                
                            cleaner_grouped[fail.handle] = {
                                "handle": fail.handle,
                                "sku": fail.sku, # Representative SKU
                                "name": title,
                                "count": 0,
                                "error": fail.error_reason,
                                "time": fail.timestamp.strftime('%H:%M:%S'),
                                "original_row": orig_data
                            }
                        cleaner_grouped[fail.handle]["count"] += 1

                    # Add the grouped cleaner fails to the visible list for the table
                    for handle, data in cleaner_grouped.items():
                        task_stats['failed_items'].append(data)
                        
                    failure_reasons_dict = {reason: len(handles) for reason, handles in api_failure_reasons_sets.items()}
                    
                    task_stats['failures'] = sum(failure_reasons_dict.values())
                    task_stats['total_products'] = task_stats.get('total_products', 0) + len(set(f.handle for f in cleaner_fails))
                    task_stats['failure_reasons'] = failure_reasons_dict
                    
                    # 5. Update AutomationTask Record (Orchestrator Responsibility)
                    task = db.session.get(AutomationTask, job.task_id)
                    if task:
                        success_count = task_stats.get('new_creations', 0) + task_stats.get('updates', 0)
                        task.status = "Success" if success_count > 0 else "Failed"
                        task.result_summary = f"{success_count}/{task_stats['total_products']} successful."
                        task.details_json = json.dumps(task_stats)
                        
                        # Record Failed Products & Clean up successful ones
                        for item in task_stats.get("failed_items", []):
                            original_row = item.get("original_row", {})
                            existing_fail = FailedProduct.query.filter_by(sku=item['sku']).first()
                            if existing_fail:
                                existing_fail.task_id = job.task_id
                                existing_fail.error_reason = item['error']
                                existing_fail.original_data_json = json.dumps(original_row)
                            else:
                                new_fail = FailedProduct(
                                    task_id=job.task_id,
                                    sku=item['sku'],
                                    handle=original_row.get('Handle', 'N/A'),
                                    error_reason=item['error'],
                                    original_data_json=json.dumps(original_row)
                                )
                                db.session.add(new_fail)
                        
                        # Success Cleanup: Remove SKUs that are now fixed
                        if task_stats.get('success_skus'):
                            for sku in task_stats['success_skus']:
                                FailedProduct.query.filter_by(sku=sku).delete()

                        # 5. Trigger Completion Notification
                        notif_msg = f"Sync Complete: {success_count} products processed."
                        if task_stats.get("failures", 0) > 0:
                            notif_msg += f" ({task_stats['failures']} failed)"
                        
                        notif_type = "success" if task_stats.get('failures', 0) == 0 else "warning"
                        new_notif = Notification(message=notif_msg, type=notif_type)
                        db.session.add(new_notif)

                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Job #{job.id} completed. DB records updated.")
                    
                    # 6. Success Reporting (Email)
                    send_sync_email('success', {
                        'task_id': job.task_id,
                        'total': task_stats['total_products'],
                        'created': task_stats.get('new_creations', 0),
                        'updated': task_stats.get('updates', 0),
                        'failures': task_stats['failures'],
                        'failure_reasons': task_stats['failure_reasons']
                    })
                except Exception as e:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Job #{job.id} CRASHED: {e}")
                    
                    # Verify job still exists before marking as failed
                    job = db.session.get(SyncJob, job.id)
                    if job:
                        job.status = "Failed"
                        job.completed_at = datetime.now()
                        
                        # Ensure task status is updated even if service crashes
                        task = db.session.get(AutomationTask, job.task_id)
                        if task:
                            task.status = "Failed"
                            task.result_summary = f"Process Error: {str(e)}"
                    
                    send_sync_email('failed', {
                        'task_id': job.task_id,
                        'total': 0,
                        'created': 0,
                        'updated': 0,
                        'failures': 0,
                        'failure_reasons': {},
                        'error': str(e)
                    })
                
                db.session.commit()
                
                # v1.0: Only signal reload if the queue is now EMPTY to prevent double/multiple refreshes
                with app.app_context():
                    pending_count = SyncJob.query.filter_by(status="Pending").count()
                
                if pending_count == 0:
                    workflow_logger.info("🏁 DASHBOARD_RELOAD_SIGNAL")
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Job #{job.id} finalized. Queue empty. UI Reload signal sent.")
                else:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] Job #{job.id} finalized. {pending_count} jobs remaining. Skipping UI reload.")
            
        # Sleep for a bit before checking again
        await asyncio.sleep(5)

async def maintenance_heartbeat():
    """Background loop that triggers scheduled maintenance checks."""
    print(f"[{datetime.now().strftime('%H:%M:%S')}] [INFO] Maintenance Heartbeat started. Monitoring cleanup schedule...")
    while True:
        try:
            # 1. Trigger the smart scheduler logic
            # This follows the Time/Day/Date preferences from settings
            run_auto_cleanup()
        except Exception as e:
            print(f"[HEARTBEAT ERROR] Maintenance cycle failed: {e}")
            
        # Check every 10 minutes to minimize CPU impact but catch the time window
        await asyncio.sleep(600)

if __name__ == "__main__":
    try:
        # Run both the job queue and the maintenance heartbeat concurrently
        loop = asyncio.get_event_loop()
        loop.create_task(maintenance_heartbeat())
        loop.run_until_complete(process_queue())
    except KeyboardInterrupt:
        print("\nWorker stopped by user.")
