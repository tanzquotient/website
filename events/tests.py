from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from events.models import Event, EventRegistration


class RegistrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(username="guest")
        # the login signal expects a request that went through the middleware
        receivers = user_logged_in.receivers
        user_logged_in.receivers = []
        user_logged_in.sender_receivers_cache.clear()
        self.client.force_login(
            self.user, backend="django.contrib.auth.backends.ModelBackend"
        )
        user_logged_in.receivers = receivers
        user_logged_in.sender_receivers_cache.clear()

    def registers(self, **kwargs) -> bool:
        event = Event.objects.create(name="Party", date=timezone.localdate(), **kwargs)
        self.client.get(reverse("events:register", args=[event.pk]))
        return EventRegistration.objects.filter(event=event, user=self.user).exists()

    def test_open_event(self):
        self.assertTrue(self.registers(registration_enabled=True))

    def test_closed_event(self):
        self.assertFalse(self.registers(registration_enabled=False))

    def test_full_event(self):
        self.assertFalse(self.registers(registration_enabled=True, max_participants=0))
