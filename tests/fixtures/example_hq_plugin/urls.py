from django.urls import path

from .views import IndexView

app_name = "example_plugin"
urlpatterns = [path("", IndexView.as_view(), name="index")]
