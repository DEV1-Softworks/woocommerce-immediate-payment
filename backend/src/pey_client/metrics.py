"""How often Pey is asked, and how often it fails to answer, as CloudWatch metrics.

Every attempt of the client publishes one line in CloudWatch's embedded metric format: an
attempt, and whether it failed. A failure is a 5xx or no response at all. A 4xx is Pey
answering, a 429 included, and is not one. The deployment alarms on failures over attempts
(`infra/stacks/backend_stack.py`, which holds the same names and is tested against these).

The metrics carry no store, no operation and no id: one series for the whole backend, so
nothing about a merchant or a payer can end up in a metric's name or dimension.

They are published only where ``POWERTOOLS_METRICS_NAMESPACE`` is set, which the deployment
does for every function. Tests and the local stack print nothing.
"""

import logging
import os

from aws_lambda_powertools.metrics import EphemeralMetrics, MetricUnit

NAMESPACE_VARIABLE = "POWERTOOLS_METRICS_NAMESPACE"
# The value of the `service` dimension. Given explicitly, so that every function publishes
# into the same series instead of one named after itself.
SERVICE = "pey_client"
ATTEMPTS = "PeyAttempts"
FAILURES = "PeyFailures"

logger = logging.getLogger("pey_client")


def record_attempt(*, failed: bool) -> None:
    """Publish one attempt. Never raises: a metric must not change what a call to Pey did."""
    namespace = os.environ.get(NAMESPACE_VARIABLE, "").strip()
    if not namespace:
        return
    try:
        metrics = EphemeralMetrics(namespace=namespace, service=SERVICE)
        metrics.add_metric(name=ATTEMPTS, unit=MetricUnit.Count, value=1)
        metrics.add_metric(name=FAILURES, unit=MetricUnit.Count, value=1 if failed else 0)
        metrics.flush_metrics()
    except Exception as error:
        # After a POST the caller still has to record what Pey answered.
        logger.warning("Pey metrics could not be published (%s)", type(error).__name__)
