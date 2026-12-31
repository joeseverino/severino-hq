"""The page of a form a repository offers: a field for each input its workflow declares, under the workflow's own name."""

from functools import cached_property
from typing import Any, override

from django import forms
from django.http import Http404
from django.urls import reverse_lazy

from hq.platform.application.page_body import Form, Notice
from hq.platform.application.repository_forms import SEND, RepositoryForm, form_named, texts

from .change_views import ChangeForm


class InputsForm(forms.Form):
    """What an operator says to start one workflow."""

    def __init__(self, *args: Any, of: RepositoryForm, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.of = of
        self.fields |= of.fields

    @property
    def sends(self) -> dict[str, Any]:
        """The command's values, of a form that is valid."""

        values = [{"name": name, "value": value} for name, value in texts(self.cleaned_data).items()]
        return {**self.of.at, "values": values}


class RepositoryFormView(ChangeForm):
    """The one page every such form is drawn and sent on. Its address holds
    what each field opens with where a press says it."""

    submits = SEND
    form_class = InputsForm
    edits = ""
    page_trail = (("Services", reverse_lazy("control_plane:services")),)
    success_url_name = "control_plane:services"
    regions = frozendict()

    @cached_property
    def of(self) -> RepositoryForm:
        found = form_named(self.kwargs)
        if found is None:
            raise Http404("No repository offers that form.")
        return found

    @override
    def get_page_title(self) -> str:
        return self.of.name

    @override
    def get_form_kwargs(self):
        return super().get_form_kwargs() | {"of": self.of}

    @override
    def get_initial(self):
        return self.request.GET.dict()

    @override
    def body(self):
        if self.of.undrawn:
            return (Notice("Not possible", self.of.undrawn),)
        note = "HQ opens a pull request and merges it once its checks pass. No server changes before Apply."
        return (Form(self.form, self.of.name, cancel=self.home(), note=note),)
