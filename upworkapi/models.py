from django.conf import settings
from django.db import models


class JobAnswer(models.Model):
    """The freelancer's own view of a job they checked. The page learns from it.

    Holds the answer and our derived scores only, no text or numbers from the
    post: Upwork's terms do not allow keeping those for more than 24 hours.
    """

    GOOD, BAD, SCAM = "good", "bad", "scam"
    CHOICES = [(GOOD, "Good for me"), (BAD, "Not for me"), (SCAM, "It's a scam")]

    id = models.BigAutoField(primary_key=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    job_id = models.CharField(max_length=32)
    answer = models.CharField(max_length=8, choices=CHOICES)
    factors = models.JSONField(default=dict)
    signs = models.JSONField(default=list)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "job_id"], name="one_answer_per_job"
            )
        ]


class FreelancerCountry(models.Model):
    """Typed in by the freelancer when their API key may not read it."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True
    )
    name = models.CharField(max_length=60)
