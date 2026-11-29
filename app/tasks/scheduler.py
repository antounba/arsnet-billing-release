"""APScheduler background jobs (auto billing, auto suspend, reminders, queues, daily backup)."""
from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.config import get_settings
from app.database import session_scope

log = logging.getLogger("arsnet.scheduler")
_scheduler: BackgroundScheduler | None = None


def _job_auto_billing() -> None:
    from app.services import billing_service, settings_service
    from app.utils.timeutil import today

    with session_scope() as db:
        billing_day = settings_service.get_int_setting(db, "auto_billing_day", 1)
        if today().day == billing_day:
            res = billing_service.generate_monthly_invoices(db)
            log.info("Auto billing: %s", res)


def _job_auto_suspend() -> None:
    from app.services import billing_service

    with session_scope() as db:
        res = billing_service.process_auto_suspend(db)
        log.info("Auto suspend: %s", res)


def _job_reminders() -> None:
    from app.services import notification_service, settings_service
    from app.utils.timeutil import now

    with session_scope() as db:
        hour = settings_service.get_int_setting(db, "reminder_hour", 9)
        if now().hour == hour:
            res = notification_service.schedule_due_reminders(db)
            log.info("Reminders scheduled: %s", res)


def _job_notification_queue() -> None:
    from app.services import notification_service

    with session_scope() as db:
        res = notification_service.process_notification_queue(db, limit=30)
        if res["processed"]:
            log.info("Notification queue: %s", res)


def _job_router_queue() -> None:
    from app.services import router_service

    with session_scope() as db:
        res = router_service.process_router_jobs(db, limit=30)
        if res["processed"]:
            log.info("Router jobs: %s", res)


def _job_daily_backup() -> None:
    from app.services import backup_service

    with session_scope() as db:
        res = backup_service.create_backup(db)
        log.info("Daily backup: %s", res["filename"])


def _job_topology_monitor() -> None:
    from app.services import settings_service, topology_service

    with session_scope() as db:
        if not settings_service.get_bool_setting(db, "topology_alert_enabled", True):
            return
        res = topology_service.scan_all_devices(db, notify_admin=True)
        if res["total"]:
            log.info("Topology monitor: %s online, %s offline (alert=%s)", res["online"], res["offline"], res["alert_sent"])


def start_scheduler() -> None:
    global _scheduler
    s = get_settings()
    if not s.scheduler_enabled or s.is_testing or _scheduler is not None:
        return
    sched = BackgroundScheduler(timezone=s.timezone)
    sched.add_job(_job_auto_billing, "cron", hour=0, minute=15, id="auto_billing", replace_existing=True)
    sched.add_job(_job_auto_suspend, "cron", hour=1, minute=0, id="auto_suspend", replace_existing=True)
    sched.add_job(_job_reminders, "cron", minute=5, id="due_reminders", replace_existing=True)
    sched.add_job(_job_notification_queue, "interval", minutes=1, id="notification_queue", replace_existing=True)
    sched.add_job(_job_router_queue, "interval", minutes=2, id="router_queue", replace_existing=True)
    sched.add_job(_job_topology_monitor, "interval", minutes=5, id="topology_monitor", replace_existing=True)
    sched.add_job(_job_daily_backup, "cron", hour=2, minute=30, id="daily_backup", replace_existing=True)
    sched.start()
    _scheduler = sched
    log.info("APScheduler started with 7 background jobs")


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        log.info("APScheduler stopped")
