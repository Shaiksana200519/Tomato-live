from app.core.errors import AppError

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"READY", "CANCELLED"},
    "READY": {"PICKED_UP", "CANCELLED"},
    "PICKED_UP": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}

TRANSITION_ROLES: dict[str, set[str]] = {
    "ACCEPTED": {"restaurant", "admin"},
    "READY": {"restaurant", "admin"},
    "PICKED_UP": {"rider", "admin"},
    "DELIVERED": {"rider", "admin"},
    "CANCELLED": {"customer", "restaurant", "admin"},
}


def validate_transition(
    current_status: str,
    target_status: str,
    actor_role: str,
    payment_status: str,
) -> None:
    target = target_status.upper()
    if target not in ALLOWED_TRANSITIONS.get(current_status, set()):
        raise AppError(
            "ILLEGAL_TRANSITION",
            f"Cannot transition order from '{current_status}' to '{target}'",
            409,
        )

    allowed_roles = TRANSITION_ROLES.get(target, set())
    if actor_role not in allowed_roles:
        raise AppError(
            "FORBIDDEN_TRANSITION",
            f"Role '{actor_role}' cannot transition order to '{target}'",
            403,
        )

    if target == "ACCEPTED" and payment_status != "SUCCEEDED":
        raise AppError(
            "PAYMENT_REQUIRED",
            "Order cannot be accepted before payment succeeds",
            409,
        )