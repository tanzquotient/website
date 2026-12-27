import logging

from django.core.management.base import BaseCommand

from courses.models import Subscribe, SubscribeState

log = logging.getLogger("tq")


class Command(BaseCommand):
    def handle(self, *args, **options):
        log.info(f"run management command: {__file__}")
        print(
            "the following subscriptions have the incorrect state CONFIRMED "
            "even though nothing is left to pay:"
        )
        count = 0
        for s in Subscribe.objects.filter(state=SubscribeState.CONFIRMED):
            if s.mark_as_paid_if_covered():
                count += 1
                print(f"{s.id} - {s.usi} - {s}")
        print(f"TOTAL fixed: {count}")
