from django.db import transaction
from django.db.models import Sum

from store.models import Product
from .models import Order, OrderItem


# Pending and processing orders reserve stock. Shipped items are no longer
# available in inventory; returns require a separate restocking operation.
ALLOWED_STATUS_TRANSITIONS = {
    "pending": {"processing", "cancelled"},
    "processing": {"shipped", "cancelled"},
    "shipped": {"delivered"},
    "delivered": {"refunded"},
    "cancelled": set(),
    "refunded": set(),
}
STOCK_RESERVATION_STATUSES = {"pending", "processing"}


class InvalidOrderStatusTransition(ValueError):
    """Raised when an order cannot move from its current status to the target."""


class InventoryInvariantError(RuntimeError):
    """Raised when order items no longer refer to all reserved products."""


@transaction.atomic
def transition_order_status(order_id, target_status):
    order = Order.objects.select_for_update().get(pk=order_id)
    current_status = order.status

    # Make retried cancellation requests idempotent.
    if target_status == current_status:
        return order, False

    allowed_targets = ALLOWED_STATUS_TRANSITIONS.get(current_status, set())
    if target_status not in allowed_targets:
        raise InvalidOrderStatusTransition(
            f"Cannot change order status from '{current_status}' to '{target_status}'."
        )

    if target_status == "cancelled" and current_status in STOCK_RESERVATION_STATUSES:
        reservations = list(
            OrderItem.objects.filter(order_id=order.pk)
            .values("product_id")
            .annotate(quantity=Sum("quantity"))
            .order_by("product_id")
        )
        quantities_by_product = {
            row["product_id"]: row["quantity"] for row in reservations
        }

        products = list(
            Product.objects.select_for_update()
            .filter(pk__in=quantities_by_product)
            .order_by("pk")
        )
        if len(products) != len(quantities_by_product):
            raise InventoryInvariantError(
                "Cannot cancel this order because a reserved product is missing."
            )

        max_stock = 2**31 - 1  # PositiveIntegerField's PostgreSQL integer ceiling.
        for product in products:
            restored_quantity = quantities_by_product[product.pk]
            if product.stock + restored_quantity > max_stock:
                raise InventoryInvariantError(
                    f"Restoring stock for product {product.pk} would exceed its limit."
                )
            product.stock += restored_quantity
            product.save(update_fields=["stock"])

    order.status = target_status
    order.save(update_fields=["status", "updated_at"])
    return order, True
