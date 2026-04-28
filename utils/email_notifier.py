"""
Shopify Automator Pro V2 - Email Notifier
==========================================
Sends sync completion/failure emails via SMTP.
"""

import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime
from config.settings import config
from utils.helpers import workflow_logger

def _get_email_config():
    """Always reads fresh SMTP config from central ConfigManager."""
    config.reload()
    return {
        'host': config.get('SMTP_HOST', 'smtp.gmail.com'),
        'port': config.get('SMTP_PORT', 587),
        'user': config.get('SMTP_USER', ''),
        'password': config.get('SMTP_PASS', ''),
        'notify': config.get('NOTIFY_EMAIL', ''),
        'base_url': config.get('APP_BASE_URL', 'http://localhost:5000').rstrip('/')
    }


def send_sync_email(status: str, summary: dict):
    """
    Sends a premium HTML sync result email notification with refined design.
    """
    cfg = _get_email_config()

    if not all([cfg['user'], cfg['password'], cfg['notify']]):
        workflow_logger.warning("📧 Email not configured — skipping notification.")
        return

    try:
        # 1. Subject line setup
        if status == "success":
            subject = f"✅ Sync Complete — #{summary.get('task_id', '?')}: {summary.get('created', 0)} New Products"
        else:
            subject = f"⚠️ Sync Completed with Errors — #{summary.get('task_id', '?')}"

        # 2. Dynamic content based on status
        primary_color = "#10b981" if status == "success" else "#ef4444"
        accent_bg = "#ecfdf5" if status == "success" else "#fef2f2"
        banner_title = "Automation Task Completed Successfully" if status == "success" else "Automation Task Completed with Errors"
        banner_icon = "https://img.icons8.com/color/96/ok--v1.png" if status == "success" else "https://img.icons8.com/color/96/error--v1.png"
        app_logo_url = "https://img.icons8.com/color/48/robot-3.png" # Standard Color Icon CDN (more reliable)
        
        # 3. Build metric cards (HTML)
        def make_card(label, val, subtext, color):
            return f"""
            <div style="background:#fff; padding:16px; border-radius:12px; border:1px solid #e2e8f0; min-width:135px; float:left; margin-right:8px; margin-bottom:10px; box-shadow: 0 1px 2px rgba(0,0,0,0.05);">
                <p style="margin:0 0 8px 0; font-size:10px; font-weight:700; color:#64748b; text-transform:uppercase; letter-spacing:0.5px;">{label}</p>
                <div style="font-size:22px; font-weight:800; color:{color}; line-height:1;">{val}</div>
                <p style="margin:8px 0 0 0; font-size:10px; color:#94a3b8; font-weight:600; line-height:1.2;">{subtext}</p>
            </div>
            """

        cards_html = (
            make_card("Created", summary.get('created', 0), f"New Products", "#10b981") +
            make_card("Updated", summary.get('updated', 0), f"Existing Products", "#3b82f6") +
            make_card("Failed", summary.get('failures', 0), f"Products", "#ef4444")
        )

        # 4. Build Failure Reasons section if applicable
        reasons_html = ""
        if summary.get('failure_reasons'):
            reasons_list = ""
            for reason, count in summary['failure_reasons'].items():
                reasons_list += f"""
                <div style="background:#fff; padding:12px 16px; border-radius:8px; border:1px solid #e2e8f0; margin-bottom:6px; display:block;">
                    <span style="color:#475569; font-size:13px; font-weight:600;">{reason}</span>
                    <span style="float:right; background:#fef2f2; color:#ef4444; font-size:10px; font-weight:700; padding:2px 8px; border-radius:4px;">{count} items</span>
                    <div style="clear:both;"></div>
                </div>
                """
            reasons_html = f"""
            <div style="margin-top:24px;">
                <p style="font-size:11px; font-weight:700; color:#94a3b8; text-transform:uppercase; margin-bottom:12px; letter-spacing:1px;">📋 Failed Products Reasons</p>
                {reasons_list}
            </div>
            """

        # 5. Main Template Body
        body = f"""
        <html>
        <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; padding: 30px 0;">
            <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 16px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 4px 15px rgba(0, 0, 0, 0.05);">
                
                <!-- Logo & Header -->
                <div style="padding: 20px 32px; border-bottom: 1px solid #f1f5f9; display: flex; align-items: center;">
                    <img src="{app_logo_url}" width="24" height="24" style="margin-right: 10px; vertical-align: middle;">
                    <span style="font-size: 15px; font-weight: 700; color: #1e293b; vertical-align: middle;">Shopify Product Automator</span>
                </div>

                <!-- Banner Section -->
                <div style="padding: 40px 32px; text-align: center;">
                    <img src="{banner_icon}" width="48" height="48" style="margin-bottom: 20px;">
                    <h1 style="font-size: 24px; font-weight: 800; color: #1e293b; margin: 0 0 12px 0; letter-spacing: -0.5px;">{banner_title}</h1>
                    <p style="font-size: 14px; color: #64748b; line-height: 1.6; margin: 0 auto; max-width: 420px;">
                        Hello, your product synchronization task #{summary.get('task_id', 'N/A')} has finished. 
                        All items have been processed according to your automation rules.
                    </p>
                </div>

                <!-- Status Bar -->
                <div style="margin: 0 32px 32px 32px; padding: 16px 20px; border-radius: 12px; background: {accent_bg}; border-left: 4px solid {primary_color};">
                    <table width="100%" cellspacing="0" cellpadding="0">
                        <tr>
                            <td><span style="color:#64748b; font-size:10px; font-weight:700; text-transform:uppercase;">Status</span></td>
                            <td align="right"><span style="color:#64748b; font-size:10px; font-style:italic;">Run ID: #{summary.get('task_id', 'N/A')}</span></td>
                        </tr>
                        <tr>
                            <td colspan="2" style="padding-top:4px;"><span style="color:{primary_color}; font-weight:800; font-size:14px;">{"✅ 100% Complete" if status == 'success' else '⚠️ Completed with errors'}</span></td>
                        </tr>
                    </table>
                </div>

                <!-- Stats Section -->
                <div style="margin: 0 32px 24px 32px;">
                    {cards_html}
                    <div style="clear:both;"></div>
                </div>

                <!-- Failure Reasons List -->
                <div style="margin: 0 32px 32px 32px;">
                    {reasons_html}
                </div>

                <!-- Action Button -->
                <div style="padding: 0 32px 40px 32px; text-align: center;">
                    <a href="{cfg['base_url']}/history/{summary.get('task_id', '')}" 
                       style="display: inline-block; background: {primary_color if status == 'failed' else '#4f46e5'}; color: #ffffff; padding: 14px 35px; border-radius: 10px; font-size: 14px; font-weight: 700; text-decoration: none; box-shadow: 0 4px 12px rgba(79, 70, 229, 0.25);">
                        { "Review Failures →" if status == 'failed' else "View Dashboard →" }
                    </a>
                    <p style="margin-top: 15px; font-size: 12px; color: #94a3b8;">
                        Need to change rules? <a href="{cfg['base_url']}/settings" style="color: #4f46e5; text-decoration: none; font-weight:600;">Manage Settings</a>
                    </p>
                </div>

                <!-- Footer -->
                <div style="padding: 30px; background: #f8fafc; border-top: 1px solid #f1f5f9; text-align: center;">
                    <p style="font-size: 11px; color: #94a3b8; margin: 0;">
                        © {datetime.now().year} Shopify Product Automator. All rights reserved.
                    </p>
                </div>

            </div>
        </body>
        </html>
        """

        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = cfg['user']
        msg['To'] = cfg['notify']
        msg.attach(MIMEText(body, 'html'))

        with smtplib.SMTP(cfg['host'], cfg['port']) as server:
            server.starttls()
            server.login(cfg['user'], cfg['password'])
            server.sendmail(cfg['user'], cfg['notify'], msg.as_string())

        workflow_logger.info(f"📧 Premium email notification sent to {cfg['notify']}")

    except Exception as e:
        workflow_logger.warning(f"📧 Email send failed: {e}")
        print(f"[EMAIL ERROR] {e}")

