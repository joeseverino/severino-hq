from django.urls import path

from .views import PostureView

urlpatterns = [path("", PostureView.as_view(), name="posture")]
