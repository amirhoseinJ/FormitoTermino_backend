# users/management/commands/sync_google_to_local.py
from __future__ import annotations
import logging
import time
from typing import Iterable
from django.core.management.base import BaseCommand
from django.contrib.auth import get_user_model
from django.utils import timezone as dj_tz
from django.db import close_old_connections
from users.google_pull import sync_user_from_google, SyncWindow

logger = logging.getLogger(__name__)
User = get_user_model()

class Command(BaseCommand):
    help = (
        "Continuously sync Google Calendar → local UserEvent. "
        "Runs in a loop and refreshes on the given interval."
    )

    def add_arguments(self, parser):
        parser.add_argument("--user-id", type=int, help="Sync only this user id")
        parser.add_argument("--lookback-days", type=int, default=30)
        parser.add_argument("--lookahead-days", type=int, default=60)
        parser.add_argument(
            "--interval",
            type=float,
            default=10.0,
            help="Seconds to wait between sync passes (default: 10.0)",
        )
        parser.add_argument(
            "--once",
            action="store_true",
            help="Run a single sync pass and exit (no loop).",
        )
        parser.add_argument(
            "--max-iterations",
            type=int,
            default=0,
            help="If > 0, stop after this many iterations (useful for testing).",
        )

    def _sync_pass(self, qs: Iterable[User], window: SyncWindow, verbosity: int) -> dict:
        """Run one full pass over the provided user queryset and return totals."""
        totals = {"created": 0, "updated": 0, "deleted": 0, "scanned": 0, "skipped": 0}
        for user in qs:
            try:
                stats = sync_user_from_google(user, window)
            except Exception as e:
                logger.exception("Sync failed for user %s: %s", user.id, e)
                totals["skipped"] += 1
                continue

            if stats.get("skipped") == "not_connected":
                totals["skipped"] += 1
                if verbosity >= 1:
                    self.stdout.write(self.style.WARNING(f"[user {user.id}] not connected"))
                continue

            for k in ("created", "updated", "deleted", "scanned"):
                totals[k] += stats.get(k, 0)

            if verbosity >= 1:
                self.stdout.write(self.style.SUCCESS(f"[user {user.id}] {stats}"))
        return totals

    def handle(self, *args, **opts):
        # Verbosity comes from Django's global -v/--verbosity option
        verbosity = int(opts.get("verbosity", 1))

        window = SyncWindow(
            lookback_days=opts["lookback_days"],
            lookahead_days=opts["lookahead_days"],
        )
        interval = float(opts["interval"])
        once = bool(opts["once"])
        max_iterations = int(opts["max_iterations"])

        if interval <= 0 and not once:
            raise SystemExit("--interval must be > 0 when not using --once")

        iteration = 0
        cumulative = {"created": 0, "updated": 0, "deleted": 0, "scanned": 0, "skipped": 0}

        try:
            while True:
                iteration += 1
                started_at = dj_tz.now()
                if verbosity >= 1:
                    self.stdout.write(f"=== Sync pass #{iteration} @ {started_at.isoformat()} ===")

                # Close old DB connections before a long pass
                close_old_connections()

                # Re-evaluate the user queryset each pass (new users may have connected)
                qs = User.objects.all()
                if opts.get("user_id"):
                    qs = qs.filter(id=opts["user_id"])

                # Run one pass
                pass_totals = self._sync_pass(qs, window, verbosity)
                for k in cumulative.keys():
                    cumulative[k] += pass_totals.get(k, 0)

                finished_at = dj_tz.now()
                duration = (finished_at - started_at).total_seconds()
                if verbosity >= 1:
                    self.stdout.write(
                        f"Pass totals: {pass_totals} | took {duration:.2f}s | next in {interval:.1f}s"
                    )
                    self.stdout.write(f"Cumulative totals: {cumulative}")

                if once:
                    break
                if max_iterations > 0 and iteration >= max_iterations:
                    break

                # Sleep until next pass; subtract work time so cadence ≈ interval
                sleep_for = max(0.0, interval - duration)
                time.sleep(sleep_for)

        except KeyboardInterrupt:
            self.stdout.write(self.style.WARNING("Interrupted by user (Ctrl-C). Exiting."))
        finally:
            close_old_connections()
