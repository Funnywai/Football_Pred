from __future__ import annotations

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from rq import Queue

from packages.ingest.triggers import (
    TRIGGER_SCAN_INTERVAL,
    TRIGGER_SCAN_MISFIRE_GRACE,
)

HONG_KONG_TIMEZONE = "Asia/Hong_Kong"


def _enqueue_daily_ingest(queue: Queue) -> None:
    queue.enqueue("apps.worker.jobs.run_daily_ingest")


def _enqueue_due_triggers(queue: Queue) -> None:
    queue.enqueue("apps.worker.jobs.enqueue_due_match_triggers")


def _enqueue_due_llm_predictions(queue: Queue) -> None:
    queue.enqueue("apps.worker.llm_jobs.enqueue_due_llm_predictions")


def _enqueue_recent_result_refresh(queue: Queue) -> None:
    queue.enqueue("apps.worker.jobs.run_recent_result_refresh")


def _enqueue_fotmob_link(queue: Queue) -> None:
    queue.enqueue("apps.worker.jobs.run_fotmob_link", job_timeout=900)


def _enqueue_official_lineup_link(queue: Queue) -> None:
    queue.enqueue("apps.worker.jobs.run_official_lineup_link", job_timeout=900)


def _enqueue_hkjc_link(queue: Queue) -> None:
    queue.enqueue("apps.worker.jobs.run_hkjc_link", job_timeout=900)


def _enqueue_settlement_scan(queue: Queue) -> None:
    queue.enqueue(
        "apps.worker.jobs.run_settlement_scan",
        job_timeout=30 * 60,
    )


def _enqueue_decision_reconciliation(queue: Queue) -> None:
    queue.enqueue("apps.worker.jobs.run_decision_reconciliation")


def _enqueue_calibration_report(queue: Queue) -> None:
    queue.enqueue("apps.worker.jobs.run_calibration_report")


def build_scheduler(
    queue: Queue | None = None,
    *,
    llm_queue: Queue | None = None,
) -> BlockingScheduler:
    grace_seconds = int(TRIGGER_SCAN_MISFIRE_GRACE.total_seconds())
    scheduler = BlockingScheduler(
        timezone=HONG_KONG_TIMEZONE,
        job_defaults={
            "misfire_grace_time": grace_seconds,
            "coalesce": True,
            "max_instances": 1,
        },
    )
    resolved = queue
    if resolved is None:
        from apps.worker.main import build_queue

        resolved = build_queue()
    resolved_llm = llm_queue
    if resolved_llm is None:
        if queue is not None:
            resolved_llm = queue
        else:
            from apps.worker.main import LLM_QUEUE_NAME, build_queue

            resolved_llm = build_queue(LLM_QUEUE_NAME)

    scheduler.add_job(
        lambda: _enqueue_daily_ingest(resolved),
        CronTrigger(hour=6, minute=0, timezone=HONG_KONG_TIMEZONE),
        id="daily-ingest",
        replace_existing=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_due_triggers(resolved),
        IntervalTrigger(
            seconds=int(TRIGGER_SCAN_INTERVAL.total_seconds()),
            timezone=HONG_KONG_TIMEZONE,
        ),
        id="match-trigger-scan",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_due_llm_predictions(resolved_llm),
        IntervalTrigger(
            seconds=int(TRIGGER_SCAN_INTERVAL.total_seconds()),
            timezone=HONG_KONG_TIMEZONE,
        ),
        id="llm-prediction-scan",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_hkjc_link(resolved),
        IntervalTrigger(hours=6, timezone=HONG_KONG_TIMEZONE),
        id="hkjc-link",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_fotmob_link(resolved),
        CronTrigger(hour=6, minute=20, timezone=HONG_KONG_TIMEZONE),
        id="fotmob-link",
        replace_existing=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_official_lineup_link(resolved),
        IntervalTrigger(hours=6, timezone=HONG_KONG_TIMEZONE),
        id="official-lineup-link",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_recent_result_refresh(resolved),
        IntervalTrigger(minutes=15, timezone=HONG_KONG_TIMEZONE),
        id="recent-result-refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_settlement_scan(resolved),
        IntervalTrigger(minutes=15, timezone=HONG_KONG_TIMEZONE),
        id="settlement-scan",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_decision_reconciliation(resolved),
        IntervalTrigger(minutes=5, timezone=HONG_KONG_TIMEZONE),
        id="decision-reconciliation",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace_seconds,
    )
    scheduler.add_job(
        lambda: _enqueue_calibration_report(resolved),
        IntervalTrigger(days=7, timezone=HONG_KONG_TIMEZONE),
        id="calibration-report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=grace_seconds,
    )
    return scheduler


def main() -> None:
    build_scheduler().start()


if __name__ == "__main__":
    main()
