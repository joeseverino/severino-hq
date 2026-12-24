from django.apps import AppConfig


# Not audited by its model: a job's one row in the log is the runner's, written as it ends.
class JobsConfig(AppConfig):
    name = "hq.domains.jobs"
    label = "jobs"
    verbose_name = "Runs"
