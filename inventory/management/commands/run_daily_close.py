import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from inventory.daily_close_service import close_business_day, run_due_auto_close
from inventory.models import DailyClose


class Command(BaseCommand):
    help = "Run automatic Close of Business (End-of-Day) sales summary if due, or force-close a specific date."

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            dest="date_str",
            help="Target business date (YYYY-MM-DD). Used with --force.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Close immediately regardless of automatic cutoff time or toggle.",
        )

    def handle(self, *args, **options):
        date_str = options.get("date_str")
        force = options.get("force")

        if force:
            if date_str:
                try:
                    target_date = datetime.date.fromisoformat(date_str)
                except ValueError as exc:
                    raise CommandError("Invalid --date format. Use YYYY-MM-DD.") from exc
            else:
                target_date = timezone.localdate()
            daily_close, created = close_business_day(
                target_date,
                actor=None,
                trigger_mode=DailyClose.TRIGGER_AUTO,
                notify=True,
            )
            if created:
                self.stdout.write(self.style.SUCCESS(f"Closed business day {target_date}: ₦{daily_close.net_sales_total}"))
            else:
                self.stdout.write(f"Business day {target_date} was already closed.")
            return

        daily_close, created = run_due_auto_close()
        if created and daily_close:
            self.stdout.write(self.style.SUCCESS(f"Auto-closed {daily_close.business_date}: ₦{daily_close.net_sales_total}"))
        else:
            self.stdout.write("No automatic End-of-Day close due right now.")
