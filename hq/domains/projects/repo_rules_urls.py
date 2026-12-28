from django.urls import path

from .views import RepoRulesView

urlpatterns = [path("", RepoRulesView.as_view(), name="repo-rules")]
