from django.urls import path

from .approval_views import HeldRequestView

app_name = "approvals"

urlpatterns = [
    path("<uuid:approval_id>/", HeldRequestView.as_view(), name="request"),
]
