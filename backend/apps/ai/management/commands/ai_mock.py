# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Local-only control of the mocked AI quota.

Usage (requires AI_MOCK_MODE=1 in a local/dev/test process):
    python manage.py ai_mock fail-after 5   # pause after 5 mock AI calls
    python manage.py ai_mock reset          # clear counter + threshold (Continue works)
"""

from django.core.management.base import BaseCommand, CommandError

from apps.ai.ai_client import _ai_mock_enabled, reset_ai_mock_state


class Command(BaseCommand):
    help = 'Local-only: trigger or reset the mocked AI quota pause.'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['fail-after', 'reset'])
        parser.add_argument('value', nargs='?', type=int)

    def handle(self, *args, **options):
        if not _ai_mock_enabled():
            raise CommandError(
                'AI mock mode is not enabled. Set AI_MOCK_MODE=1 with DEBUG/TESTING on, '
                'and never in production.'
            )
        action = options['action']
        if action == 'reset':
            reset_ai_mock_state()
            self.stdout.write(self.style.SUCCESS('AI mock state reset (Continue will proceed).'))
            return
        value = options.get('value')
        if value is None or value < 1:
            raise CommandError('fail-after requires a positive integer, e.g. ai_mock fail-after 5')
        reset_ai_mock_state(fail_after=value)
        self.stdout.write(self.style.SUCCESS(f'AI mock will simulate a quota pause after {value} calls.'))
