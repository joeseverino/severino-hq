"""Session pages about the machine API, mounted by the ``hq.api`` domain."""

from django.urls import path

from .reference import ReferenceView

app_name = "api_reference"
urlpatterns = [path("", ReferenceView.as_view(), name="reference")]
