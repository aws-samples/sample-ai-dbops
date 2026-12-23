"""SNS side of the grouped daily report: read-only subscription checks, explicit subscribe, publish.

An SNS topic delivers to every confirmed subscriber, so the runner publishes only when the
observed subscriptions equal the group's desired e-mail list exactly. Any extra, pending,
missing or non-email subscription blocks the publish (fail closed). Nothing here unsubscribes.
Standard SNS is at-least-once: a publish whose outcome is unknown is reported as uncertain and is
never retried automatically.
"""
import re

PENDING = "PendingConfirmation"


class PublishRejected(RuntimeError):
    """SNS answered with a client error: the message was not accepted."""

    def __init__(self, code):
        super().__init__(f"SNS rejected the publish ({code})")
        self.code = code


class PublishUncertain(RuntimeError):
    """The request may or may not have been accepted; never retried automatically."""

    def __init__(self, cause):
        super().__init__(f"SNS publish outcome unknown ({cause})")
        self.cause = cause


def classify_publish_error(exc):
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        code = str((response.get("Error") or {}).get("Code") or "ClientError")[:64]
        if isinstance(status, int) and 400 <= status < 500:
            return PublishRejected(code)
    if type(exc).__name__ in ("ParamValidationError",):
        return PublishRejected(type(exc).__name__)
    return PublishUncertain(type(exc).__name__)


def mask_email(address):
    local, _, domain = str(address).partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def subject_for(text):
    """SNS subjects allow UTF-8 but no control characters or line breaks, at most 100 characters."""
    cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", str(text)).strip()
    return cleaned[:100] or "AI DBOps daily report"


class SnsGateway:
    def __init__(self, client=None, region=None):
        if client is None:
            import boto3
            from botocore.config import Config
            client = boto3.client("sns", region_name=region,
                                  config=Config(retries={"total_max_attempts": 1}))
        self.client = client

    def subscriptions(self, topic_arn, max_pages=50):
        items, token = [], None
        for _ in range(max_pages):
            kwargs = {"TopicArn": topic_arn}
            if token:
                kwargs["NextToken"] = token
            page = self.client.list_subscriptions_by_topic(**kwargs)
            items.extend(page.get("Subscriptions") or [])
            token = page.get("NextToken")
            if not token:
                return items
        raise RuntimeError("subscription listing exceeded the page budget; refusing to guess the audience")

    def verify(self, group):
        """Read-only. ``ok`` only when the confirmed audience equals the desired list exactly."""
        topic = group["topic_arn"]
        response = self.client.get_topic_attributes(TopicArn=topic)
        attributes = response.get("Attributes") if isinstance(response, dict) else None
        desired = {email.lower(): email for email in group["emails"]}
        confirmed, pending, extra, foreign = set(), set(), [], []
        for item in self.subscriptions(topic):
            protocol, endpoint = item.get("Protocol"), str(item.get("Endpoint") or "")
            arn = str(item.get("SubscriptionArn") or "")
            if protocol != "email":
                foreign.append({"protocol": str(protocol)[:32], "subscription_arn": arn if arn != PENDING else None})
                continue
            key = endpoint.lower()
            if key not in desired:
                extra.append({"endpoint": mask_email(endpoint), "pending": arn == PENDING})
            elif arn == PENDING:
                pending.add(key)
            elif not arn.startswith(topic + ":"):
                extra.append({"endpoint": mask_email(endpoint), "pending": False, "foreign_arn": True})
            else:
                confirmed.add(key)
        missing = sorted(set(desired) - confirmed - pending)
        problems = []
        if not isinstance(attributes, dict) or attributes.get("TopicArn") != topic:
            problems.append("topic_attributes_unverified")
        elif attributes.get("FifoTopic") == "true":
            problems.append("fifo_topic")
        if extra:
            problems.append("extra_subscribers")
        if foreign:
            problems.append("non_email_subscriptions")
        if pending:
            problems.append("pending_confirmation")
        if missing:
            problems.append("missing_subscriptions")
        return {"group_id": group["id"], "topic_arn": topic, "ok": not problems, "problems": problems,
                "desired": len(desired), "confirmed": len(confirmed),
                "pending": sorted(mask_email(desired[key]) for key in pending),
                "missing": [desired[key] for key in missing], "extra": extra, "non_email": foreign}

    def reconcile(self, group, execute=False, acknowledged=False):
        """Plan by default. With execute+acknowledged, subscribe missing desired e-mails only."""
        report = self.verify(group)
        plan = [{"action": "subscribe", "protocol": "email", "endpoint": email} for email in report["missing"]]
        manual = ([{"action": "remove_manually", **item} for item in report["extra"]]
                  + [{"action": "remove_manually", **item} for item in report["non_email"]])
        result = {"verify": report, "plan": plan, "manual_actions": manual, "executed": [],
                  "note": "No subscription is ever removed by this tool. New subscriptions stay "
                          "PendingConfirmation until each recipient confirms by e-mail; publishing stays "
                          "blocked until the audience matches exactly."}
        if not execute:
            return result
        if not acknowledged:
            raise PermissionError("subscribing changes the live SNS audience; pass the explicit acknowledgement")
        for step in plan:
            response = self.client.subscribe(TopicArn=group["topic_arn"], Protocol="email",
                                             Endpoint=step["endpoint"], ReturnSubscriptionArn=True)
            result["executed"].append({"endpoint": mask_email(step["endpoint"]),
                                       "subscription_arn": response.get("SubscriptionArn")})
        return result

    def publish(self, topic_arn, subject, message):
        try:
            response = self.client.publish(TopicArn=topic_arn, Subject=subject_for(subject), Message=message)
        except Exception as exc:
            raise classify_publish_error(exc) from None
        message_id = response.get("MessageId") if isinstance(response, dict) else None
        if not message_id:
            raise PublishUncertain("no MessageId in the response")
        return message_id
