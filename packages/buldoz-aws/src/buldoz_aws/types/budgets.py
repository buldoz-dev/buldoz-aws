"""AWS::Budgets::Budget — global (the Budgets API answers in us-east-1); identity the name.

Tags live in ``ResourceTags`` (the type's tag property). Amounts travel as
strings (``"20.0"``) and are read back as numbers. The natural key is nested
(``Budget.BudgetName``): ``matches`` compares the name. Notifications are
create-only, as in CloudFormation (docs/plan/m4-infra-types.md).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from buldoz_provider.errors import CloudError

from .base import Ctx, Driver, Found, Identifier, Props, paginate, tag_list

_BUDGET = ("BudgetName", "BudgetType", "TimeUnit")
_NOTIFICATION = ("NotificationType", "ComparisonOperator", "Threshold", "ThresholdType")
DEFAULT_THRESHOLD_TYPE = "PERCENTAGE"  # what Budgets applies when a notification has none


def _number(value: Any) -> int | float:
    number = float(value)
    return int(number) if number.is_integer() else number


def _budget_to_api(budget: Props) -> dict[str, Any]:
    out = {k: budget[k] for k in _BUDGET if budget.get(k) is not None}
    limit = budget.get("BudgetLimit")
    if limit:
        out["BudgetLimit"] = {"Amount": str(limit["Amount"]), "Unit": limit["Unit"]}
    return out


def _notifications_to_api(items: list[Props] | None) -> list[dict[str, Any]]:
    return [{"Notification": {k: v for k, v in item["Notification"].items() if v is not None},
             "Subscribers": [dict(s) for s in item["Subscribers"]]} for item in items or []]


class Budget(Driver):
    type_name = "aws:AWS::Budgets::Budget"
    service = "budgets"

    def _account(self, ctx: Ctx) -> str:
        return str(ctx.instance["account"])

    def _arn(self, ctx: Ctx, name: str) -> str:
        return f"arn:{ctx.instance.get('partition', 'aws')}:budgets::{self._account(ctx)}:budget/{name}"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        budget = props["Budget"]
        params: dict[str, Any] = {"AccountId": self._account(ctx), "Budget": _budget_to_api(budget)}
        if props.get("NotificationsWithSubscribers"):
            params["NotificationsWithSubscribers"] = _notifications_to_api(props["NotificationsWithSubscribers"])
        if tags:
            params["ResourceTags"] = tag_list(tags)
        ctx.client("budgets").create_budget(**params)
        return {"Id": budget["BudgetName"]}

    def _found(self, ctx: Ctx, raw: dict[str, Any]) -> Found:
        budgets, account, name = ctx.client("budgets"), self._account(ctx), raw["BudgetName"]
        budget: Props = {k: raw[k] for k in _BUDGET if raw.get(k) is not None}
        if raw.get("BudgetLimit"):
            budget["BudgetLimit"] = {"Amount": _number(raw["BudgetLimit"]["Amount"]),
                                     "Unit": raw["BudgetLimit"]["Unit"]}
        notifications = []
        for notification in paginate(budgets, "describe_notifications_for_budget", "Notifications",
                                     AccountId=account, BudgetName=name):
            subscribers = list(paginate(budgets, "describe_subscribers_for_notification", "Subscribers",
                                        AccountId=account, BudgetName=name, Notification=notification))
            item = {k: notification[k] for k in _NOTIFICATION if notification.get(k) is not None}
            item["Threshold"] = _number(item["Threshold"])
            # Real AWS leaves PERCENTAGE out of what it returns (12-16 night: sent
            # PERCENTAGE, read back without ThresholdType), so every plan showed a
            # change of this create-only property: the budget was replaced. The
            # effective value is read back; the registry's nested default
            # (/NotificationsWithSubscribers/*/Notification/ThresholdType) covers a
            # program that leaves it out.
            item.setdefault("ThresholdType", DEFAULT_THRESHOLD_TYPE)
            notifications.append({"Notification": item, "Subscribers": [
                {"SubscriptionType": s["SubscriptionType"], "Address": s["Address"]} for s in subscribers]})
        tags = budgets.list_tags_for_resource(ResourceARN=self._arn(ctx, name)).get("ResourceTags") or []
        props: Props = {"Budget": budget, "ResourceTags": tag_list({t["Key"]: t.get("Value", "") for t in tags}),
                        "Id": name}
        if notifications:
            props["NotificationsWithSubscribers"] = notifications
        return Found({"Id": name}, props)

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        raw = ctx.client("budgets").describe_budget(AccountId=self._account(ctx), BudgetName=identifier["Id"])
        return self._found(ctx, raw["Budget"])

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        if patch.get("Budget") is not None:
            new = _budget_to_api({**patch["Budget"], "BudgetName": identifier["Id"]})
            ctx.client("budgets").update_budget(AccountId=self._account(ctx), NewBudget=new)

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("budgets").delete_budget(AccountId=self._account(ctx), BudgetName=identifier["Id"])

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("budgets").tag_resource(ResourceARN=self._arn(ctx, identifier["Id"]), ResourceTags=tag_list(tags))

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("budgets").untag_resource(ResourceARN=self._arn(ctx, identifier["Id"]), ResourceTagKeys=keys)

    def matches(self, found: Found, key: Props) -> bool:
        want = (key.get("Budget") or {}).get("BudgetName")
        return want is not None and (found.properties.get("Budget") or {}).get("BudgetName") == want

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        for raw in paginate(ctx.client("budgets"), "describe_budgets", "Budgets", AccountId=self._account(ctx)):
            try:
                yield self._found(ctx, raw)
            except CloudError as exc:  # deleted between list and read
                if exc.error_class != "NotFound":
                    raise
