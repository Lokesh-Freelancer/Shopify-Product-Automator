"""
Shopify Automator Pro V1.0 - Database Models
============================================
Defines the schema for users and automation task history.
"""

from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(255), nullable=False) # Stores hashed password

    def set_password(self, plain_password):
        """Hash and store the password."""
        self.password = generate_password_hash(plain_password)

    def check_password(self, plain_password):
        """Verify password against stored hash."""
        return check_password_hash(self.password, plain_password)

class AutomationTask(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    filename = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(50), default="Processing") # Processing, Success, Failed
    result_summary = db.Column(db.String(500), nullable=True)
    timestamp = db.Column(db.DateTime, default=datetime.now)
    log_path = db.Column(db.String(255), nullable=True)
    details_json = db.Column(db.Text, nullable=True) # JSON string for granular stats
    total_products = db.Column(db.Integer, default=0)
    processed_products = db.Column(db.Integer, default=0)

    @staticmethod
    def get_system_stats():
        """Calculates aggregate statistics across all successful tasks."""
        import json
        
        stats = {}
        # Initialize totals and latest run contributions
        for key in ["created", "updated", "processed", "skus", "images", "failed"]:
            stats[f"total_{key}"] = 0
            stats[f"{key}_growth"] = 0
            
        all_success = AutomationTask.query.filter_by(status='Success').order_by(AutomationTask.id.asc()).all()
        
        latest_vals = {k: 0 for k in ["created", "updated", "processed", "skus", "images"]}
        
        for i, t in enumerate(all_success):
            if t.details_json:
                try:
                    details = json.loads(t.details_json)
                    creations = int(details.get('new_creations', 0))
                    updates = int(details.get('updates', 0))
                    failures = int(details.get('failures', 0))
                    p_skus = int(details.get('processed_skus', 0))
                    p_imgs = int(details.get('total_images_scraped', 0))
                    p_total = int(details.get('total_products', creations + updates + failures))
                    
                    stats["total_created"] += creations
                    stats["total_updated"] += updates
                    stats["total_processed"] += p_total
                    stats["total_skus"] += p_skus
                    stats["total_images"] += p_imgs
                    
                    # If this is the most recent task, track its contribution for growth
                    if i == len(all_success) - 1:
                        latest_vals["created"] = creations
                        latest_vals["updated"] = updates
                        latest_vals["processed"] = p_total
                        latest_vals["skus"] = p_skus
                        latest_vals["images"] = p_imgs
                except: pass
        
        # Calculate Growth Percentages: (Latest / (Total - Latest)) * 100
        # This shows how much the total increased due to the latest run.
        def calc_growth(current_total, latest_val):
            prev_total = current_total - latest_val
            if prev_total <= 0:
                return 100 if latest_val > 0 else 0
            return round((latest_val / prev_total) * 100, 1)

        stats["created_growth"] = calc_growth(stats["total_created"], latest_vals["created"])
        stats["updated_growth"] = calc_growth(stats["total_updated"], latest_vals["updated"])
        stats["processed_growth"] = calc_growth(stats["total_processed"], latest_vals["processed"])
        stats["skus_growth"] = calc_growth(stats["total_skus"], latest_vals["skus"])
        stats["images_growth"] = calc_growth(stats["total_images"], latest_vals["images"])

        # Failed Products Growth logic using unique handles (instead of variants)
        all_failures = FailedProduct.query.all()
        unique_failed_handles = set(f.handle for f in all_failures)
        stats["total_failed"] = len(unique_failed_handles)
        
        latest_task = all_success[-1] if all_success else None
        if latest_task:
            latest_fails = [f for f in all_failures if f.task_id == latest_task.id]
            stats["failed_growth"] = calc_growth(stats["total_failed"], len(set(f.handle for f in latest_fails)))
        
        # Detailed Failures logic
        stats["image_issues"] = sum(1 for f in all_failures if "image" in f.error_reason.lower())
        stats["api_issues"] = sum(1 for f in all_failures if any(x in f.error_reason.lower() for x in ["api", "rate", "400", "422"]))
        stats["total_tasks"] = AutomationTask.query.count()
        
        return stats

class FailedProduct(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.Integer, db.ForeignKey('automation_task.id'))
    sku = db.Column(db.String(100), unique=True)
    handle = db.Column(db.String(255))
    error_reason = db.Column(db.Text) 
    original_data_json = db.Column(db.Text) # Storing full product row data
    timestamp = db.Column(db.DateTime, default=datetime.now)

class SyncJob(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.Integer, db.ForeignKey('automation_task.id'))
    status = db.Column(db.String(20), default="Pending") # Pending, Running, Success, Failed
    priority = db.Column(db.Integer, default=1)
    file_path = db.Column(db.String(512))
    created_at = db.Column(db.DateTime, default=datetime.now)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)

class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    message = db.Column(db.String(500), nullable=False)
    type = db.Column(db.String(50), default="info") # info, success, warning, error
    is_read = db.Column(db.Boolean, default=False)
    timestamp = db.Column(db.DateTime, default=datetime.now)

def init_db(app):
    with app.app_context():
        db.create_all()
        # Create default admin if not exists
        if not User.query.filter_by(username="admin").first():
            admin = User(username="admin")
            admin.set_password("admin_password") # Password is now securely hashed
            db.session.add(admin)
            db.session.commit()
            
        # [v1.0] Lightweight Migration: Add progress columns if missing
        try:
            from sqlalchemy import text
            # Ignore errors if columns already exist
            db.session.execute(text("ALTER TABLE automation_task ADD COLUMN total_products INTEGER DEFAULT 0"))
            db.session.execute(text("ALTER TABLE automation_task ADD COLUMN processed_products INTEGER DEFAULT 0"))
            db.session.commit()
        except Exception:
            db.session.rollback()
