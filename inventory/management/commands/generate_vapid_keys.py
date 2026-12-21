from django.core.management.base import BaseCommand

from inventory.webpush_utils import generate_vapid_keypair


class Command(BaseCommand):
    help = "Generate a VAPID P-256 keypair for browser / PWA Web Push notifications."

    def handle(self, *args, **options):
        public_key, private_key = generate_vapid_keypair()
        self.stdout.write("Add these lines to your environment (.env):")
        self.stdout.write(f"WEBPUSH_VAPID_PUBLIC_KEY={public_key}")
        self.stdout.write(f"WEBPUSH_VAPID_PRIVATE_KEY={private_key}")
        self.stdout.write("WEBPUSH_VAPID_SUBJECT=mailto:owner@example.com")
