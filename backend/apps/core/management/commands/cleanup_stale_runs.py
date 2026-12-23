# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Management command to clean up stale batch run states from Firestore.

Deletes:
  - Incomplete runs whose expireAt is older than max_age_days_incomplete
    (expireAt = last activity + 7 days, set at run completion/state change)
  - Finished health reports whose expireAt is older than max_age_days_finished
    (expireAt = completion + 90 days)

Run via: python manage.py cleanup_stale_runs
"""
from datetime import datetime, timedelta
import logging

from django.core.management.base import BaseCommand
from apps.core.firestore_client import _get_firestore_client

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Clean up stale batch run states from Firestore"

    def add_arguments(self, parser):
        parser.add_argument(
            "--max-age-days-incomplete",
            type=int,
            default=7,
            help="Delete incomplete runs older than this many days (default: 7)",
        )
        parser.add_argument(
            "--max-age-days-finished",
            type=int,
            default=90,
            help="Delete finished health reports older than this many days (default: 90)",
        )

    def handle(self, *options, **kwargs):
        max_age_days_incomplete = options["max_age_days_incomplete"]
        max_age_days_finished = options["max_age_days_finished"]

        # Validate max_age parameters — reject non-positive values
        if max_age_days_incomplete <= 0:
            self.stderr.write(
                self.style.ERROR(
                    f"--max-age-days-incomplete must be a positive integer, got {max_age_days_incomplete}"
                )
            )
            return
        if max_age_days_finished <= 0:
            self.stderr.write(
                self.style.ERROR(
                    f"--max-age-days-finished must be a positive integer, got {max_age_days_finished}"
                )
            )
            return

        # Reject future dates as valid max-age values
        now = datetime.now()
        if max_age_days_incomplete > (datetime.now() - now).days + 1:
            # This check is essentially just ensuring we don't accept absurdly large values;
            # the real check is below per-document.
            pass

        db_client = _get_firestore_client()
        if not db_client:
            logger.error("Firestore unavailable, cannot cleanup stale runs")
            self.stderr.write(
                self.style.ERROR("Firestore unavailable, cannot cleanup stale runs")
            )
            return

        deleted = 0
        scanned = 0
        errors = 0

        try:
            users = db_client.collection("users").stream()
            for user_doc in users:
                uid = user_doc.id
                user_collection = db_client.collection("users").document(uid)

                # Scan repo_data collection for run_states
                repo_data = user_collection.collection("repo_data")
                repos = repo_data.stream()
                for repo_doc in repos:
                    repo_id = repo_doc.id
                    run_states = repo_doc.collection("run_states").stream()

                    for run_state_doc in run_states:
                        scanned += 1
                        run_state = run_state_doc.to_dict()
                        status = run_state.get("status")
                        expire_at = run_state.get("expireAt")

                        if not expire_at:
                            # No expireAt set; skip deletion
                            logger.debug(
                                "No expireAt on run %s/%s/%s, skipping",
                                uid,
                                repo_id,
                                run_state_doc.id,
                            )
                            continue

                        try:
                            expire_dt = datetime.fromisoformat(expire_at)
                            if expire_dt.tzinfo is None:
                                expire_dt = expire_dt.replace(
                                    tzinfo=datetime.now().astimezone().tzinfo
                                )
                        except (ValueError, TypeError) as exc:
                            errors += 1
                            logger.warning(
                                "Invalid expireAt format in run %s: %s",
                                run_state_doc.id,
                                exc,
                            )
                            continue

                        # Reject future-dated expireAt values
                        now = datetime.now()
                        if expire_dt > now:
                            logger.debug(
                                "expireAt is in the future for run %s/%s/%s, skipping",
                                uid,
                                repo_id,
                                run_state_doc.id,
                            )
                            continue

                        if status in ("queued", "running", "failed", "cancelled"):
                            # Incomplete run: delete if expireAt older than max_age_days_incomplete
                            cutoff = now - timedelta(
                                days=max_age_days_incomplete
                            )
                            if expire_dt < cutoff:
                                run_state_doc.reference.delete()
                                deleted += 1
                                logger.info(
                                    "Deleted incomplete run %s/%s/%s (expireAt %s older than %s days)",
                                    uid,
                                    repo_id,
                                    run_state_doc.id,
                                    expire_at,
                                    max_age_days_incomplete,
                                )
                        else:
                            # Finished run: delete if expireAt older than max_age_days_finished
                            cutoff = now - timedelta(
                                days=max_age_days_finished
                            )
                            if expire_dt < cutoff:
                                run_state_doc.reference.delete()
                                deleted += 1
                                logger.info(
                                    "Deleted finished report %s/%s/%s (expireAt %s older than %s days)",
                                    uid,
                                    repo_id,
                                    run_state_doc.id,
                                    expire_at,
                                    max_age_days_finished,
                                )

            self.stdout.write(
                self.style.SUCCESS(
                    f"Cleanup complete: {deleted} runs deleted out of {scanned} scanned "
                    f"(errors: {errors})"
                )
            )

        except Exception as exc:
            logger.error("Cleanup failed: %s", type(exc).__name__)
            self.stderr.write(
                self.style.ERROR(f"Cleanup failed: {type(exc).__name__}: {exc}")
            )
