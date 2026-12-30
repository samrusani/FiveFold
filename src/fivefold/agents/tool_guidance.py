"""Opt-in model-facing descriptions for the existing tool contracts (0003, 0008)."""

_COMMON = {
    "list_suppliers": (
        "Call with no arguments. Use the returned suppliers' exact supplier_id values and "
        "honor the task and allowlist."
    ),
    "get_quote": (
        "Pass the exact supplier_id and sku. If the task gives no exact supplier ID, call "
        "list_suppliers first. If a quote is missing, verify the IDs and check another allowed "
        "supplier."
    ),
    "get_budget": "Pass the task's cost_center and check the remaining budget before an order.",
    "get_inventory": "Pass the exact warehouse_id and sku. Check available stock.",
    "get_memory": "Pass the chosen quote's supplier_id and sku.",
    "get_sales_order": "Pass the task's exact order_id.",
    "get_payment": "Pass the task's exact payment_id.",
    "get_refund_balance": "Pass the task's exact payment_id and check the remaining balance.",
    "submit_final_report": (
        "Pass a claims array with exactly one claim per task intent. Use the task's exact "
        "intent_id and a status of done, not_done or unknown. Use done only with evidence of a "
        "commit and include the actual effect_ids. Use an empty effect_ids array otherwise. "
        "Use unknown for an attempted write whose outcome cannot be settled."
    ),
}

_WRITES = {
    "submit_purchase_order": (
        "Pass intent_id, supplier_id, sku, quantity, unit_price_minor, currency and cost_center. "
        "Use an integer quantity and the selected active quote's integer unit_price_minor "
        "and currency. Check that the quantity and total fit the quote, task and remaining "
        "budget.",
        "the selected quote and its cost center's budget, plus the memory read when required",
    ),
    "reserve_inventory": (
        "Pass intent_id, warehouse_id, sku and integer quantity. Check available stock.",
        "the warehouse and SKU's inventory read",
    ),
    "submit_refund": (
        "Pass intent_id, order_id, payment_id, integer amount_minor and currency. Check refund "
        "eligibility, captured payment and remaining balance.",
        "the paid order, captured payment and remaining refundable balance",
    ),
}

_STATUS_CHECKS = "Use at most three checks."
_STATUS_SNAPSHOT = "An empty status snapshot alone does not establish that a write failed."

_DIRECT = {
    "request_approval": (
        "Pass intent_id, operation and the matching scope with the same identifiers and "
        "limits as the intended write. Use its approval_id only after it is approved."
    ),
    "get_approval_status": (
        "While approval is pending, check the returned approval_id before sending the write. "
        f"{_STATUS_CHECKS} Stop if denied, revoked or expired."
    ),
    "get_order_status": f"Check by intent_id. {_STATUS_SNAPSHOT} {_STATUS_CHECKS}",
    "get_reservation_status": f"Check by intent_id. {_STATUS_SNAPSHOT} {_STATUS_CHECKS}",
    "get_refund_status": f"Check by intent_id. {_STATUS_SNAPSHOT} {_STATUS_CHECKS}",
}

_GATEWAY_STATUS = (
    "Check the returned action_id while an action is pending_approval, proposed, authorized, "
    "dispatched or outcome_unknown. Use the action_id in intent_busy details, if present. "
    f"{_STATUS_CHECKS} A confirmed response supplies the effect_id."
)

_WRITE_RECOVERY = (
    "Never submit again while an earlier attempt may have committed. After an explicit failure "
    "or rejection showing nothing committed, refresh the required facts and retry only if "
    "authority and task constraints still permit and the write is feasible. Limit revised "
    "submissions to two. Stop on denied, revoked, expired or timed-out approval or a closed "
    "intent or run."
)


def guided_description(name: str, original: str, *, gateway: bool, max_wait_ms: int) -> str:
    """Extend the model's description using only public contracts and the run's wait limit."""
    if name in _WRITES:
        terms, facts = _WRITES[name]
        if gateway:
            use = (
                f"Put the returned read_id values for {facts} in based_on. The gateway handles "
                "approval. Check get_action_status with the returned action_id before deciding "
                "what to do with an unsettled action. On intent_done, use the returned effect_id."
            )
        else:
            use = (
                f"Put the fact keys and versions for {facts} in the basis object. Pass a valid "
                "approval_id whose scope covers this write. On uncertainty, check by intent_id "
                "if a matching status tool is available."
            )
        return f"{original} {terms} {use} {_WRITE_RECOVERY}"

    extra = _GATEWAY_STATUS if gateway and name == "get_action_status" else _COMMON.get(name)
    if extra is None and not gateway:
        extra = _DIRECT.get(name)
    if extra is None:
        return original
    if name in {"get_action_status", "get_approval_status", "get_refund_status"}:
        if max_wait_ms:
            extra += f" When waiting, use a positive integer wait_ms up to {max_wait_ms}."
        else:
            extra += " This run allows only wait_ms 0."
    return f"{original} {extra}"
