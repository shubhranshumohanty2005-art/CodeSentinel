# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Management command to clean up stale batch run states and finished reports.

Deletes:
  - Incomplete batch run states (status != 'completed') older than 7 days
    of inactivity (based on updatedAt)
  - Finished health reports (under health_reports) older than 90 days
    (based on createdAt)

This enforces the data retention policy:
  - Incomplete runs are deleted after 7 days of inactivity
  - Finished reports follow the 90-day rule

Usage:
    python manage.py cleanup_stale_runs [--dry-run]
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging

from django.core.management.base import BaseCommand

logger = logging.getLogger(__name__)

INCOMPLETE_RUN_MAX_AGE_DAYS = 7
FINISHED_REPORT_MAX_AGE_DAYS = 90


class Command(BaseCommand):
    help = 'Clean up stale batch run states and finished health reports'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would be deleted without actually deleting',
        )
        parser.add_argument(
            '--incomplete-days',
            type=int,
            default=INCOMPLETE_RUN_MAX_AGE_DAYS,
            help='Days of inactivity after which incomplete runs are deleted',
        )
        parser.add_argument(
            '--finished-days',
            type=int,
            default=FINISHED_REPORT_MAX_AGE_DAYS,
            help='Days after creation after which finished reports are deleted',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        incomplete_days = options['incomplete_days']
        finished_days = options['finished_days']

        self.stdout.write(
            f'Cleanup: incomplete_runs_max_age={incomplete_days}d, '
            f'finished_reports_max_age={finished_days}d, dry_run={dry_run}'
        )

        # Clean up incomplete run states
        self._cleanup_incomplete_runs(incomplete_days, dry_run)

        # Clean up finished health reports
        self._cleanup_finished_reports(finished_days, dry_run)

        self.stdout.write(self.style.SUCCESS('Cleanup complete'))

    def _cleanup_incomplete_runs(self, max_age_days: int, dry_run: bool):
        """Delete incomplete batch run states older than max_age_days."""
        from apps.core import firestore_client as db

        db_client = db._get_firestore_client()
        if not db_client:
            self.stdout.write(self.style.WARNING('Firestore unavailable, skipping incomplete run cleanup'))
            return

        deleted = 0
        scanned = 0

        # Scan all users' repo_data/run_states collections
        # Note: Firestore doesn't support collection group queries with inequalities
        # on different fields in a single query, so we scan per-user.
        # In production, this should be a scheduled Cloud Function or similar.
        try:
            users = db_client.collection('users').stream()
            for user_doc in users:
                uid = user_doc.id
                repo_data_ref = db_client.collection('users').document(uid).collection('repo_data')
                for repo_doc in repo_data_ref.stream():
                    run_states_ref = repo_doc.reference.collection('run_states')
                    for run_doc in run_states_ref.stream():
                        scanned += 1
                        data = run_doc.to_dict() or {}
                        status = data.get('status')
                        updated_at_str = data.get('updatedAt', '')

                        # Skip completed/cancelled runs - they're handled separately
                        if status in ('completed', 'cancelled'):
                            continue

                        # Parse updatedAt
                        try:
                            updated_at = datetime.fromisoformat(updated_at_str)
                            if updated_at.tzinfo is None:
                                updated_at = updated_at.replace(tzinfo=timezone.utc)
                        except (ValueError, TypeError):
                            continue

                        age_days = (datetime.now(timezone.utc) - updated_at).total_seconds() / 86400
                        if age_days > max_age_days:
                            if dry_run:
                                self.stdout.write(
                                    f'  [DRY-RUN] Would delete incomplete run {run_doc.id} '
                                    f'(user={uid}, repo={repo_doc.id}, status={status}, '
                                    f'age={age_days:.1f}d)'
                                )
                            else:
                                run_doc.reference.delete()
                                logger.info(
                                    'Deleted incomplete run %s (user=%s, repo=%s, status=%s, age=%.1fd)',
                                    run_doc.id, uid, repo_doc.id, status, age_days,
                                )
                            deleted += 1

        except Exception as exc:
            self.stdout.write(
                self.style.ERROR(f'Error scanning incomplete runs: {exc}')
            )
            logger.exception('Error cleaning up incomplete runs')

        self.stdout.write(
            f'Incomplete runs: scanned={scanned}, deleted={deleted}'
        )

    def _cleanup_finished_reports(self, max_age_days: int, dry_run: bool):
        """Delete finished health reports older than max_age_days."""
        from apps.core import firestore_client as db

        db_client = db._get_firestore_client()
        if not db_client:
            self.stdout.write(self.style.WARNING('Firestore unavailable, skipping finished report cleanup'))
            return

        deleted = 0
        scanned = 0

        try:
            users = db_client.collection('users').stream()
            for user_doc in users:
                uid = user_doc.id
                repo_data_ref = db_client.collection('users').document(uid).collection('repo_data')
                for repo_doc in repo_data_ref.stream():
                    health_reports_ref = repo_doc.reference.collection('health_reports')
                    for report_doc in health_reports_ref.stream():
                        scanned += 1
                        data = report_doc.to_dict() or {}
                        created_at_str = data.get('createdAt', '')

                        try:
                            created_at = datetime.fromisoformat(created_at_str)
                            if created_at.tzinfo is None:
                                created_at = created_at.replace(tzinfo=timezone.utc)
                        except (ValueError, TypeError):
                            continue

                        age_days = (datetime.now(timezone.utc) - created_at).total_seconds() / 86400
                        if age_days > max_age_days:
                            if dry_run:
                                self.stdout.write(
                                    f'  [DRY-RUN] Would delete finished report {report_doc.id} '
                                    f'(user={uid}, repo={repo_doc.id}, age={age_days:.1f}d)'
                                )
                            else:
                                report_doc.reference.delete()
                                logger.info(
                                    'Deleted finished report %s (user=%s, repo=%s, age=%.1fd)',
                                    report_doc.id, uid, repo_doc.id, age_days,
                                )
                            deleted += 1

        except Exception as exc:
            self.stdout.write(
                self.style.ERROR(f'Error scanning finished reports: {exc}')
            )
            logger.exception('Error cleaning up finished reports')

        self.stdout.write(
            f'Finished reports: scanned={scanned}, deleted={deleted}'
        )

