"""
Shopify Automator Pro V1.0 - Flask Web Server
============================================
Handles the modern web interface, authentication, and task orchestration.
"""

import os
import json
import time
import threading
import asyncio
import io
import pandas as pd
from datetime import datetime
from pathlib import Path
from dotenv import set_key, dotenv_values
from flask import Flask, render_template, request, jsonify, Response, stream_with_context, redirect, url_for, flash
from flask_login import LoginManager, login_user, login_required, logout_user, current_user

from config.settings import (
    DATA_DIR, LOG_DIR, BASE_DIR, config
)
from models import db, User, AutomationTask, Notification, FailedProduct, SyncJob, init_db
from shopify.shopify_client import ShopifyClient

app = Flask(__name__)
# [v1.0 Security Audit] Load Secret Key from Config (Environment)
app.config['SECRET_KEY'] = config.get('SECRET_KEY', 'default-dev-key-123')

# Windows-Safe Database Pathing
db_path = DATA_DIR / "database.sqlite"
app.config['SQLALCHEMY_DATABASE_DATA_PATH'] = str(db_path)
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path.as_posix()}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Initialize DB & Login Manager
db.init_app(app)
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

with app.app_context():
    init_db(app)

# Jinja Filter for JSON parsing
@app.template_filter('from_json')
def from_json_filter(s):
    try:
        return json.loads(s) if s else {}
    except:
        return {}

@app.template_filter('timeago')
def timeago_filter(date):
    if not date:
        return 'Recently processed'
    now = datetime.now()
    diff = now - date
    days = diff.days
    seconds = diff.seconds

    if days > 365:
        years = days // 365
        return f"Processed {years} year{'s' if years > 1 else ''} ago"
    elif days > 30:
        months = days // 30
        return f"Processed {months} month{'s' if months > 1 else ''} ago"
    elif days > 0:
        if days == 1:
            return "Processed yesterday"
        return f"Processed {days} days ago"
    elif seconds > 3600:
        hours = seconds // 3600
        return f"Processed {hours} hour{'s' if hours > 1 else ''} ago"
    elif seconds > 60:
        minutes = seconds // 60
        return f"Processed {minutes} minute{'s' if minutes > 1 else ''} ago"
    else:
        return "Processed just now"

@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))

def _generate_failure_csv(failures, filename_prefix="failed_products"):
    """Shared helper to generate a repair-ready CSV from FailedProduct records."""
    if not failures:
        return None
        
    rows = []
    for f in failures:
        try:
            data = json.loads(f.original_data_json)
            # Add error reason as the very last column
            data["Shopify_Error_Reason"] = f.error_reason
            rows.append(data)
        except: continue
        
    if not rows:
        return None

    df = pd.DataFrame(rows)
    # Move Error Column to the end
    cols = [c for c in df.columns if c != 'Shopify_Error_Reason'] + ['Shopify_Error_Reason']
    df = df[cols]
    
    output = io.StringIO()
    df.to_csv(output, index=False)
    output.seek(0)
    
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-disposition": f"attachment; filename={filename_prefix}.csv"}
    )

# -----------------------------------------------------------------------------
# ROUTES
# -----------------------------------------------------------------------------

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = User.query.filter_by(username=username).first()
        
        if user and user.check_password(password):
            login_user(user)
            return redirect(url_for('dashboard'))
        else:
            return render_template('login.html', error="Invalid credentials.")
            
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/')
@login_required
def dashboard():
    # 1. Fetch Aggregate Stats (Centralized in model)
    sys_stats = AutomationTask.get_system_stats()
    
    # 2. Queue List (For the new UI table)
    queue_jobs = SyncJob.query.filter(SyncJob.status.in_(['Pending', 'Running'])).order_by(SyncJob.created_at.asc()).all()
    
    # 3. Stats Summary
    pending_jobs = sum(1 for j in queue_jobs if j.status == 'Pending')
    running_jobs = sum(1 for j in queue_jobs if j.status == 'Running')
    
    # Active Tasks (from History table, for backward compatibility with existing JS)
    active_task = AutomationTask.query.filter_by(status='Processing').order_by(AutomationTask.id.desc()).first()
    
    # NEW: Tight verification for 'Running' jobs - ensure they actually exist in the DB
    actual_running_jobs = SyncJob.query.filter_by(status='Running').count()
    
    # Now consider both history processing and active queue running state
    active_count = 1 if (active_task or actual_running_jobs > 0 or pending_jobs > 0) else 0
    
    # Recent Activity (for the history section)
    tasks = AutomationTask.query.order_by(AutomationTask.timestamp.desc()).limit(5).all()
    
    stats = {
        "total_processed": f"{sys_stats['total_processed']:,}",
        "total_products": f"{sys_stats['total_created']:,}",
        "total_created": f"{sys_stats['total_created']:,}",
        "total_updated": f"{sys_stats['total_updated']:,}",
        "total_failed": f"{sys_stats['total_failed']:,}",
        "total_tasks": f"{sys_stats['total_tasks']:,}",
        "total_skus": f"{sys_stats['total_skus']:,}",
        "total_images": f"{sys_stats['total_images']:,}",
        
        # Growth Metrics
        "processed_growth": sys_stats['processed_growth'],
        "created_growth": sys_stats['created_growth'],
        "updated_growth": sys_stats['updated_growth'],
        "failed_growth": sys_stats['failed_growth'],
        "skus_growth": sys_stats['skus_growth'],
        "images_growth": sys_stats['images_growth'],
        
        "active_count": active_count,
        "pending_jobs": pending_jobs,
        "running_jobs": running_jobs
    }

    return render_template('dashboard.html', 
                           active_page='dashboard', 
                           history=tasks, 
                           stats=stats, 
                           active_task=active_task, 
                           queue_jobs=queue_jobs,
                           notify_email=config.get('NOTIFY_EMAIL', ''))

@app.route('/history')
@login_required
def history():
    # Pagination Setup
    page = request.args.get('page', 1, type=int)
    pagination = AutomationTask.query.order_by(AutomationTask.timestamp.desc()).paginate(page=page, per_page=10, error_out=False)
    tasks = pagination.items
    
    # Calculate Aggregate Stats (Across ALL tasks)
    sys_stats = AutomationTask.get_system_stats()
        
    success_rate = 0
    if sys_stats["total_processed"] > 0:
        success_rate = ((sys_stats["total_created"] + sys_stats["total_updated"]) / sys_stats["total_processed"]) * 100
        
    history_stats = {
        "total_processed": f"{sys_stats['total_processed']:,}",
        "total_created": f"{sys_stats['total_created']:,}",
        "total_updated": f"{sys_stats['total_updated']:,}",
        "total_failed": f"{sys_stats['total_failed']:,}",
        "total_tasks": f"{sys_stats['total_tasks']:,}",
        "total_skus": f"{sys_stats['total_skus']:,}",
        "total_images": f"{sys_stats['total_images']:,}",
        "success_rate": round(success_rate, 1)
    }
    
    return render_template('history.html', 
                           active_page='history', 
                           history=tasks, 
                           pagination=pagination,
                           stats=history_stats)

@app.route('/history/<int:task_id>')
@login_required
def task_details(task_id):
    task = db.session.get(AutomationTask, task_id)
    if not task:
        flash("Task not found.", "error")
        return redirect(url_for('history'))
    
    try:
        details = json.loads(task.details_json) if task.details_json else {}
    except:
        details = {}
    
    return render_template('task_details.html', task=task, details=details, active_page='history')

@app.route('/history/clear', methods=['POST'])
@login_required
def clear_history():
    try:
        # 1. Force wipe all records unconditionally to fix UI ghosting bugs
        # We use a session-level delete for better relationship handling if any
        AutomationTask.query.delete()
        SyncJob.query.delete()
        Notification.query.delete()
        FailedProduct.query.delete()
        
        # 2. Reset the ID sequences securely (Handle cases where sqlite_sequence might not exist yet)
        from sqlalchemy import text
        try:
            db.session.execute(text("DELETE FROM sqlite_sequence WHERE name IN ('automation_task', 'sync_job', 'failed_product', 'notification')"))
        except Exception as seq_err:
            print(f"[RESET INFO] sqlite_sequence not found or inaccessible (skipping): {seq_err}")
            
        # 3. Physical File Cleanup: Remove all task files to ensure a 100% clean state
        import shutil
        uploads_dir = DATA_DIR / "uploads"
        processed_dir = DATA_DIR / "processed"
        
        for folder in [uploads_dir, processed_dir]:
            if folder.exists():
                for filename in os.listdir(str(folder)):
                    file_path = folder / filename
                    try:
                        if os.path.isfile(str(file_path)) or os.path.islink(str(file_path)):
                            os.unlink(str(file_path))
                        elif os.path.isdir(str(file_path)):
                            shutil.rmtree(str(file_path))
                    except Exception as fe:
                        print(f"[CLEANUP ERROR] Could not delete {file_path}: {fe}")

        db.session.commit()
        flash("System fully reset. History, queue, statistics, files, and ID sequences have been permanently cleared.", "success")
    except Exception as e:
        db.session.rollback()
        print(f"[RESET ERROR] {e}")
        flash(f"Error clearing history: {e}", "error")
    return redirect(url_for('history'))

@app.route('/upload', methods=['POST'])
@login_required
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': 'No file segment found.'}), 400
        
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No file selected.'}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.csv', '.xlsx']:
        return jsonify({'error': 'Unsupported file format.'}), 400

    # 1. Create Task Record (For History) - We do this FIRST to get a unique ID
    task = AutomationTask(filename=file.filename, status="Queued")
    db.session.add(task)
    db.session.commit() # Commit here to get the task.id
    
    # 2. Save file with unique name
    unique_filename = f"Task_{task.id}{ext}"
    upload_path = DATA_DIR / "uploads" / unique_filename
    file.save(str(upload_path))
    
    # 3. Add to Job Queue
    new_job = SyncJob(task_id=task.id, file_path=str(upload_path), status="Pending")
    db.session.add(new_job)
    
    # 4. Instant Log Cleanup: Truncate workflow.log here so the user doesn't see old logs
    # while waiting for the worker to pick up the job (approx 5s sleep).
    try:
        log_file = LOG_DIR / "workflow.log"
        if log_file.exists():
            with open(str(log_file), 'w', encoding='utf-8') as f:
                f.truncate(0)
    except: pass
    
    db.session.commit()

    return jsonify({'message': 'Task added to queue.', 'task_id': task.id, 'status': 'Queued'})

@app.route('/guide')
@login_required
def guide():
    return render_template('guide.html', active_page='guide')

@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings_page():
    env_path = BASE_DIR / '.env'
    
    if request.method == 'POST':
        # Get form data
        shopify_url = request.form.get('shopify_url')
        shopify_token = request.form.get('shopify_token')
        yorkwall_user = request.form.get('yorkwall_user')
        yorkwall_pass = request.form.get('yorkwall_pass')
        scraper_workers = request.form.get('scraper_workers')
        scraper_delay = request.form.get('scraper_delay')
        default_inventory = request.form.get('default_inventory')
        default_status = request.form.get('default_status')
        default_vendor = request.form.get('default_vendor')
        default_type = request.form.get('default_type')
        api_mode = request.form.get('api_mode')
        smtp_host = request.form.get('smtp_host')
        smtp_port = request.form.get('smtp_port')
        smtp_user = request.form.get('smtp_user')
        smtp_pass = request.form.get('smtp_pass')
        notify_email = request.form.get('notify_email')
        cleanup_days = request.form.get('cleanup_days')
        cleanup_enabled = request.form.get('cleanup_enabled') == 'on'
        cleanup_frequency = request.form.get('cleanup_frequency')
        cleanup_time = request.form.get('cleanup_time')
        cleanup_day = request.form.get('cleanup_day')
        cleanup_date = request.form.get('cleanup_date')
        
        if shopify_url: set_key(str(env_path), 'SHOPIFY_STORE_URL', shopify_url)
        if shopify_token and shopify_token != '****************': set_key(str(env_path), 'SHOPIFY_ACCESS_TOKEN', shopify_token)
        if yorkwall_user: set_key(str(env_path), 'YORKWALL_USERNAME', yorkwall_user)
        if yorkwall_pass and yorkwall_pass != '****************': set_key(str(env_path), 'YORKWALL_PASSWORD', yorkwall_pass)
        if scraper_workers: set_key(str(env_path), 'SCRAPER_MAX_CONCURRENT', scraper_workers)
        if scraper_delay: set_key(str(env_path), 'SCRAPER_WAIT_TIME', scraper_delay)
        if default_inventory: set_key(str(env_path), 'DEFAULT_INVENTORY', default_inventory)
        if default_status: set_key(str(env_path), 'DEFAULT_STATUS', default_status)
        if default_vendor: set_key(str(env_path), 'DEFAULT_VENDOR', default_vendor)
        if default_type: set_key(str(env_path), 'DEFAULT_PRODUCT_TYPE', default_type)
        if api_mode: set_key(str(env_path), 'API_MODE', api_mode)
        if smtp_host: set_key(str(env_path), 'SMTP_HOST', smtp_host)
        if smtp_port: set_key(str(env_path), 'SMTP_PORT', smtp_port)
        if smtp_user: set_key(str(env_path), 'SMTP_USER', smtp_user)
        if notify_email: set_key(str(env_path), 'NOTIFY_EMAIL', notify_email)
        if cleanup_days: set_key(str(env_path), 'CLEANUP_DAYS', cleanup_days)
        set_key(str(env_path), 'CLEANUP_ENABLED', str(cleanup_enabled))
        if cleanup_frequency: set_key(str(env_path), 'CLEANUP_FREQUENCY', cleanup_frequency)
        if cleanup_time: set_key(str(env_path), 'CLEANUP_TIME', cleanup_time)
        if cleanup_day: set_key(str(env_path), 'CLEANUP_DAY', cleanup_day)
        if cleanup_date: set_key(str(env_path), 'CLEANUP_DATE', cleanup_date)
        
        # [v1.0] Force reload the central config manager to push changes to the worker instantly
        config.reload()
        
        flash("Settings saved successfully! Worker and Sync Engines have been updated with the new configuration.", "success")
        return redirect(url_for('settings_page'))

    # GET request: load current config via central manager
    config.reload() # Ensure we show exactly what's on disk
    
    return render_template('settings.html', 
                           active_page='settings',
                           api_mode=config.get('API_MODE', 'REST'),
                           shopify_url=config.get('SHOPIFY_STORE_URL', ''),
                           yorkwall_user=config.get('YORKWALL_USERNAME', ''),
                           scraper_workers=config.get('SCRAPER_MAX_CONCURRENT', 7),
                           scraper_delay=config.get('SCRAPER_WAIT_TIME', 5.0),
                           default_inventory=config.get('DEFAULT_INVENTORY', 100),
                           default_status=config.get('DEFAULT_STATUS', 'Active'),
                           default_vendor=config.get('DEFAULT_VENDOR', 'Global Supply Corp'),
                           default_type=config.get('DEFAULT_PRODUCT_TYPE', 'Wallpaper'),
                           smtp_host=config.get('SMTP_HOST', 'smtp.gmail.com'),
                           smtp_port=config.get('SMTP_PORT', 587),
                           smtp_user=config.get('SMTP_USER', ''),
                           notify_email=config.get('NOTIFY_EMAIL', ''),
                           cleanup_days=config.get('CLEANUP_DAYS', 7),
                           cleanup_enabled=config.get('CLEANUP_ENABLED', True),
                           cleanup_frequency=config.get('CLEANUP_FREQUENCY', 'Weekly'),
                           cleanup_time=config.get('CLEANUP_TIME', '02:00'),
                           cleanup_day=config.get('CLEANUP_DAY', 'Sunday'),
                           cleanup_date=config.get('CLEANUP_DATE', 1))

@app.route('/settings/change-password', methods=['POST'])
@login_required
def change_password():
    current_pw = request.form.get('current_password')
    new_pw = request.form.get('new_password')
    confirm_pw = request.form.get('confirm_password')

    if not current_user.check_password(current_pw):
        flash("Current password is incorrect.", "error")
        return redirect(url_for('settings_page'))

    if not new_pw or len(new_pw) < 6:
        flash("New password must be at least 6 characters.", "error")
        return redirect(url_for('settings_page'))

    if new_pw != confirm_pw:
        flash("New passwords do not match.", "error")
        return redirect(url_for('settings_page'))

    current_user.set_password(new_pw)
    db.session.commit()
    flash("Password changed successfully!", "success")
    return redirect(url_for('settings_page'))

@app.route('/settings/test-connection', methods=['POST'])
@login_required
def test_shopify_connection():
    client = ShopifyClient()
    success = asyncio.run(client.test_connection())
    if success:
        return jsonify({'status': 'success', 'message': 'Successfully connected to Shopify!'})
    else:
        return jsonify({'status': 'error', 'message': 'Connection failed. Please check your credentials.'})

@app.context_processor
def inject_notifications():
    if current_user.is_authenticated:
        unread_notifications = Notification.query.filter_by(is_read=False).order_by(Notification.timestamp.desc()).limit(10).all()
        unread_count = Notification.query.filter_by(is_read=False).count()
        return dict(unread_notifications=unread_notifications, unread_count=unread_count)
    return dict(unread_notifications=[], unread_count=0)

@app.route('/notifications/fetch')
@login_required
def fetch_notifications():
    notifs = Notification.query.order_by(Notification.timestamp.desc()).limit(10).all()
    return jsonify([{
        'id': n.id,
        'message': n.message,
        'type': n.type,
        'is_read': n.is_read,
        'timestamp': n.timestamp.strftime('%H:%M %p')
    } for n in notifs])

@app.route('/notifications/mark-read', methods=['POST'])
@login_required
def mark_notifications_read():
    Notification.query.filter_by(is_read=False).update({Notification.is_read: True})
    db.session.commit()
    return jsonify({'status': 'success'})

@app.route('/failed-products')
@login_required
def failed_products():
    failures = FailedProduct.query.order_by(FailedProduct.timestamp.desc()).all()
    
    # Aggregate by Product Handle
    grouped_failures = {}
    for f in failures:
        if f.handle not in grouped_failures:
            grouped_failures[f.handle] = {
                "handle": f.handle,
                "variants_count": 0,
                "error_reasons": set(),
                "timestamp": f.timestamp,
                "task_id": f.task_id,
                "sku_sample": f.sku # Show first SKU as reference
            }
        grouped_failures[f.handle]["variants_count"] += 1
        grouped_failures[f.handle]["error_reasons"].add(f.error_reason)
    
    # Sort by timestamp desc
    failures_list = list(grouped_failures.values())
    failures_list.sort(key=lambda x: x['timestamp'], reverse=True)

    # 3. Fetch Aggregate Stats (Centralized in model)
    sys_stats = AutomationTask.get_system_stats()
    stats = {
        "total": len(grouped_failures),
        "total_skus": len(failures),
        "image_issues": sys_stats['image_issues'],
        "api_issues": sys_stats['api_issues']
    }
    
    return render_template('failed_products.html', active_page='failed', failures=failures_list, stats=stats)

@app.route('/failed-products/export')
@login_required
def export_failed_products():
    failures = FailedProduct.query.all()
    if not failures:
        flash("No failed products to export.", "info")
        return redirect(url_for('failed_products'))
        
    response = _generate_failure_csv(failures, "failed_products_repair_all")
    if not response:
        flash("Could not generate failure report.", "error")
        return redirect(url_for('failed_products'))
    return response

@app.route('/history/<int:task_id>/export-failed')
@login_required
def export_task_failed_products(task_id):
    task = db.session.get(AutomationTask, task_id)
    if not task:
        flash("Task not found.", "error")
        return redirect(url_for('history'))
        
    failures = FailedProduct.query.filter_by(task_id=task_id).all()
    if not failures:
        flash("No failed products found for this task.", "info")
        return redirect(url_for('task_details', task_id=task_id))
        
    response = _generate_failure_csv(failures, f"failed_skus_task_{task_id}")
    if not response:
        flash("Failure data for this task is no longer available in memory.", "warning")
        return redirect(url_for('task_details', task_id=task_id))
    return response

@app.route('/api/active-task')
@login_required
def get_active_task():
    # Find the most recent task that is currently being processed
    task = AutomationTask.query.filter(AutomationTask.status.in_(['Processing', 'Running'])).order_by(AutomationTask.id.desc()).first()
    if task:
        return jsonify({
            'active': True,
            'id': task.id,
            'filename': task.filename,
            'processed': task.processed_products,
            'total': task.total_products,
            'status': task.status,
            'started_at': task.timestamp.strftime('%Y-%m-%d %H:%M:%S')
        })
    return jsonify({'active': False})

@app.route('/stream-logs')
@login_required
def stream_logs():
    def generate():
        log_file = LOG_DIR / "workflow.log"
        yield "data: [WEB MONITOR CONNECTED]\n\n"
        
        # Try to open the log file, wait if it doesn't exist yet
        wait_attempts = 0
        while not log_file.exists() and wait_attempts < 10:
            time.sleep(0.5)
            wait_attempts += 1
            
        if not log_file.exists():
            yield "data: [STILL WAITING FOR ENGINE TO INITIALIZE LOGS...]\n\n"
        else:
            with open(str(log_file), 'r', encoding='utf-8') as f:
                # 🔥 FIX (V1.0): Seek to the end of the file to ignore old reload signals
                f.seek(0, 2)
                
                while True:
                    line = f.readline()
                    if line:
                        yield f"data: {line}\n\n"
                    else:
                        time.sleep(0.1)
                        
    return Response(stream_with_context(generate()), mimetype="text/event-stream")

if __name__ == '__main__':
    # Auto-start the background job worker (no need to run worker.py manually)
    def _start_worker():
        """Runs the queue worker and maintenance engine in a background daemon thread."""
        try:
            # Import worker logic here to avoid circular imports
            from worker import process_queue, maintenance_heartbeat
            import asyncio
            
            async def run_both():
                # Start maintenance loop in background
                asyncio.create_task(maintenance_heartbeat())
                # Block on process_queue (which runs infinitely)
                await process_queue()
                
            asyncio.run(run_both())
        except Exception as e:
            print(f"[WORKER ERROR] Background worker failed to start: {e}")
    
    # Only start worker in the main reloader process to avoid duplicates in debug mode
    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        worker_thread = threading.Thread(target=_start_worker, daemon=True, name="SmartQueueWorker")
        worker_thread.start()
        print("[INFO] Smart Queue Worker started in background. [OK]")
    else:
        print("[INFO] Main process waiting for reloader...")
    
    app.run(debug=True, port=5001) # V2 runs on port 5001
