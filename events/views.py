from django.contrib.auth.decorators import login_required
from django.db import IntegrityError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from events.models import Event, EventCategory
from events.models.event_registration import EventRegistration


def detail(request, event_id):
    template_name = "events/event_detail.html"
    event = get_object_or_404(Event, pk=event_id)
    if not event.can_be_viewed_by(request.user):
        raise Http404()
    context = {
        "event": event,
        "user": request.user,
        "user_registered": event.is_registered(request.user),
    }
    return render(request, template_name, context)


def category_detail(request: HttpRequest, category_id: int) -> HttpResponse:
    template_name = "events/category_detail.html"
    category = get_object_or_404(EventCategory, pk=category_id)
    context = {
        "events": Event.displayed_events.visible_to(request.user)
        .future()
        .filter(category=category)
        .all(),
        "use_cards": False,
        "title": category.name,
        "text": category.description,
        "image": category.image,
        "show_when_no_events": True,
    }
    return render(request, template_name, context)


def archive(request: HttpRequest, year: int | None = None):
    template_name = "events/archive.html"
    today = timezone.now()
    first_event = Event.objects.filter(published=True).order_by("date").first()
    min_year = first_event.date.year if first_event else today.year
    if year is None:
        year = today.year
    else:
        if year > today.year:
            return redirect("events:archive", today.year)
        if year < min_year:
            return redirect("events:archive", min_year)

    context = {
        "year": year,
        "events": Event.objects.filter(published=True, date__year=year, date__lt=today)
        .all()
        .order_by("date"),
        "max_year": today.year,
        "min_year": min_year,
    }
    return render(request, template_name, context)


@login_required
def register(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    if not event.can_be_viewed_by(request.user):
        raise Http404()
    # the page only hides the button, the link itself has to refuse too
    if not event.registration_possible():
        return redirect("events:detail", event_id)
    user_id = request.user.id
    try:
        registration = EventRegistration(user_id=user_id, event_id=event_id)
        registration.save()
    except IntegrityError:
        pass  # Already registered
    return redirect("events:registration_confirmation", event_id)


@login_required
def unregister(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    if not event.can_be_viewed_by(request.user):
        raise Http404()
    user_id = request.user.id
    try:
        registration = EventRegistration.objects.get(user_id=user_id, event_id=event_id)
        registration.delete()
    except EventRegistration.DoesNotExist:
        pass  # Already unregistered
    return redirect("events:registration_removed", event_id)


def registration_confirmation(request, event_id):
    template_name = "events/event_detail.html"
    event = get_object_or_404(Event, pk=event_id)
    if not event.can_be_viewed_by(request.user):
        raise Http404()
    context = {
        "event": event,
        "user": request.user,
        "user_registered": event.is_registered(request.user),
        "is_registration_confirmation": True,
    }
    return render(request, template_name, context)


def registration_removed(request, event_id):
    template_name = "events/event_detail.html"
    event = get_object_or_404(Event, pk=event_id)
    if not event.can_be_viewed_by(request.user):
        raise Http404()
    context = {
        "event": event,
        "user": request.user,
        "user_registered": event.is_registered(request.user),
        "is_registration_removed": True,
    }
    return render(request, template_name, context)
