from django.urls import path

from .views import IndexView, NoteView

app_name = "example_extension"
urlpatterns = [path("", IndexView.as_view(), name="index"), path("<slug:slug>/", NoteView.as_view(), name="note")]
