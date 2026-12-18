import csv
from datetime import date, timedelta
import json
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render

from .audit_presenter import (
    build_reference_lookup,
    friendly_object_type,
    group_history_entries,
    present_log,
)
from .models import AuditLog, UserProfile
from .views import role_required


def _parse_iso_date(raw_value):
    value = (raw_value or "").strip()
    if not value:
        return None, ""
    try:
        return date.fromisoformat(value), value
    except ValueError:
        return None, ""


def _filtered_audit_logs(request):
    logs = AuditLog.objects.select_related("actor")
    query = request.GET.get("q", "").strip()
    action = request.GET.get("action", "").strip()
    actor = request.GET.get("actor", "").strip()
    object_type = request.GET.get("object_type", "").strip()
    date_from, date_from_raw = _parse_iso_date(request.GET.get("date_from"))
    date_to, date_to_raw = _parse_iso_date(request.GET.get("date_to"))

    if query:
        logs = logs.filter(
            Q(summary__icontains=query)
            | Q(object_label__icontains=query)
            | Q(object_id__icontains=query)
            | Q(actor_name__icontains=query)
            | Q(request_path__icontains=query)
        )
    if action:
        logs = logs.filter(action=action)
    if actor:
        logs = logs.filter(actor_name__icontains=actor)
    if object_type:
        logs = logs.filter(object_type=object_type)
    if date_from:
        logs = logs.filter(created_at__date__gte=date_from)
    if date_to:
        logs = logs.filter(created_at__date__lte=date_to)

    filters = {
        "q": query,
        "action": action,
        "actor": actor,
        "object_type": object_type,
        "date_from": date_from_raw,
        "date_to": date_to_raw,
    }
    return logs, filters


@role_required([UserProfile.ROLE_ADMIN])
def audit_history(request):
    logs, filters = _filtered_audit_logs(request)

    paginator = Paginator(logs, 50)
    page_obj = paginator.get_page(request.GET.get("page"))
    day_groups = group_history_entries(list(page_obj.object_list))

    distinct_object_types = (
        AuditLog.objects.exclude(object_type="")
        .values_list("object_type", flat=True)
        .distinct()
        .order_by("object_type")
    )
    object_type_choices = [
        (value, friendly_object_type(value)) for value in distinct_object_types
    ]
    staff_names = (
        AuditLog.objects.exclude(actor_name="")
        .values_list("actor_name", flat=True)
        .distinct()
        .order_by("actor_name")
    )

    active_params = {k: v for k, v in filters.items() if v}
    context = {
        "page_obj": page_obj,
        "day_groups": day_groups,
        "total_count": paginator.count,
        "query": filters["q"],
        "selected_action": filters["action"],
        "selected_actor": filters["actor"],
        "selected_object_type": filters["object_type"],
        "date_from": filters["date_from"],
        "date_to": filters["date_to"],
        "has_filters": bool(active_params),
        "export_querystring": urlencode(active_params),
        "actions": AuditLog.ACTION_CHOICES,
        "object_type_choices": object_type_choices,
        "staff_names": staff_names,
    }
    return render(request, "inventory/audit_history.html", context)


@role_required([UserProfile.ROLE_ADMIN])
def audit_detail(request, pk):
    log = get_object_or_404(AuditLog.objects.select_related("actor"), pk=pk)
    related_logs = []
    if log.request_path:
        window_start = log.created_at - timedelta(seconds=2)
        window_end = log.created_at + timedelta(seconds=2)
        related_logs = list(
            AuditLog.objects.select_related("actor")
            .filter(
                actor_name=log.actor_name,
                request_path=log.request_path,
                created_at__gte=window_start,
                created_at__lte=window_end,
            )
            .exclude(pk=log.pk)
            .order_by("-created_at", "-pk")[:20]
        )

    lookup = build_reference_lookup([log, *related_logs])
    entry = present_log(log, lookup)
    related_entries = [present_log(item, lookup) for item in related_logs]

    return render(
        request,
        "inventory/audit_detail.html",
        {
            "log": log,
            "entry": entry,
            "related_entries": related_entries,
        },
    )


@role_required([UserProfile.ROLE_ADMIN])
def audit_export_csv(request):
    logs, _ = _filtered_audit_logs(request)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="staff_action_history.csv"'
    writer = csv.writer(response)
    writer.writerow([
        "Timestamp", "Staff", "Action", "Object Type", "Object ID", "Object",
        "Summary", "Before", "After", "Metadata", "Method", "Path", "IP Address"
    ])
    for log in logs:
        writer.writerow([
            log.created_at, log.actor_name, log.action, log.object_type, log.object_id,
            log.object_label, log.summary, json.dumps(log.before, ensure_ascii=False),
            json.dumps(log.after, ensure_ascii=False), json.dumps(log.metadata, ensure_ascii=False),
            log.request_method, log.request_path, log.ip_address or "",
        ])
    return response
