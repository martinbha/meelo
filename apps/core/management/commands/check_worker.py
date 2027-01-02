"""Whether the worker in this container is alive, for its own health check.

A reachable database says nothing about the loop that takes jobs. The worker
records a heartbeat each time round that loop, so this reads the newest one
written from this host. Reading a screenshot can take longer than a heartbeat is
allowed to age, so a job that is running and not yet overdue also counts.
"""

from __future__ import annotations

import socket
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.core.models import WorkerHeartbeat
from apps.processing.models import ProcessingJob


class Command(BaseCommand):
    help = "Exit with an error unless this container's worker is taking or running jobs."

    def handle(self, *args: Any, **options: Any) -> None:
        now = timezone.now()
        heartbeat = (
            WorkerHeartbeat.objects.filter(worker_id__startswith=f"{socket.gethostname()}:")
            .order_by("-last_seen_at")
            .first()
        )
        if heartbeat is None:
            raise CommandError("This worker has not started taking jobs.")
        if now - heartbeat.last_seen_at <= timedelta(
            seconds=settings.WORKER_HEARTBEAT_STALE_SECONDS
        ):
            self.stdout.write("The worker is taking jobs.")
            return
        # The heartbeat is written just before a job is claimed, so a job this
        # worker is running was locked after it.
        if ProcessingJob.objects.filter(
            status=ProcessingJob.Status.RUNNING,
            locked_at__gte=heartbeat.last_seen_at,
            locked_at__gt=now - timedelta(seconds=settings.PROCESSING_STUCK_AFTER_SECONDS),
        ).exists():
            self.stdout.write("The worker is running a job.")
            return
        raise CommandError("The worker has stopped taking jobs.")
