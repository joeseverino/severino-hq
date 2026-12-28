from django.urls import path

from .views import WatchingView

urlpatterns = [path("", WatchingView.as_view(), name="watching")]
