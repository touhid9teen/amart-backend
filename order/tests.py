from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from rest_framework.test import APIClient

from order.inventory import InvalidOrderStatusTransition, transition_order_status
from order.models import Order, OrderItem
from order.serializers import OrderSerializer
from store.models import Product
from users.models import User


class OrderInventoryTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            email="customer@example.com",
            password="test-password",
            first_name="Test",
            last_name="Customer",
        )
        self.admin = User.objects.create_user(
            email="admin@example.com",
            password="test-password",
            first_name="Test",
            last_name="Admin",
            role="admin",
        )
        self.product = Product.objects.create(
            name="Test Product",
            mrp="15.00",
            sellingPice="10.00",
            ItemQuantityType="piece",
            stock=5,
        )

    def create_order(self, *, status="pending", quantity=1):
        order = Order.objects.create(
            user=self.customer,
            address="Test address",
            total_amount="50.00",
            delivery_charge="40.00",
            status=status,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            quantity=quantity,
        )
        return order

    def test_create_order_calculates_total_and_reserves_stock(self):
        payload = {
            "address": "Delivery address",
            "first_name": "Test",
            "last_name": "Customer",
            "phone": "01712345678",
            "email": "ignored@example.com",
            "order_notes": "",
            "items": [{"product_id": self.product.pk, "quantity": 2}],
            "total_amount": "0.01",
            "delivery_charge": "0.00",
        }
        serializer = OrderSerializer(
            data=payload,
            context={"request": SimpleNamespace(user=self.customer)},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        order = serializer.save()

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 3)
        self.assertEqual(order.total_amount, 60)
        self.assertEqual(order.delivery_charge, 40)
        self.assertEqual(order.user.email, "customer@example.com")
        self.assertNotIn("email", serializer.fields)

    def test_cancellation_restores_reserved_stock_once(self):
        self.product.stock = 4  # One unit remains reserved by the order.
        self.product.save(update_fields=["stock"])
        order = self.create_order()
        client = APIClient()
        client.force_authenticate(self.admin)
        url = reverse("admin-order-status", kwargs={"pk": order.pk})

        response = client.patch(url, {"status": "cancelled"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 5)

        repeated = client.patch(url, {"status": "cancelled"}, format="json")
        self.assertEqual(repeated.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 5)

    def test_invalid_transition_does_not_change_order_or_stock(self):
        self.product.stock = 4
        self.product.save(update_fields=["stock"])
        order = self.create_order(status="delivered")
        client = APIClient()
        client.force_authenticate(self.admin)
        response = client.patch(
            reverse("admin-order-status", kwargs={"pk": order.pk}),
            {"status": "cancelled"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertEqual(self.product.stock, 4)

    def test_transition_out_of_reserving_status_is_rejected(self):
        order = self.create_order(status="pending")
        stock_before = self.product.stock
        with self.assertRaises(InvalidOrderStatusTransition):
            transition_order_status(order.pk, "delivered")
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(self.product.stock, stock_before)


class ConcurrentOrderCancellationTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.customer = User.objects.create_user(
            email="customer@example.com",
            password="test-password",
            first_name="Test",
            last_name="Customer",
        )
        self.product = Product.objects.create(
            name="Shared Product",
            mrp="15.00",
            sellingPice="10.00",
            ItemQuantityType="piece",
            stock=0,
        )
        self.orders = []
        for _ in range(2):
            order = Order.objects.create(
                user=self.customer,
                address="Test address",
                total_amount="50.00",
                delivery_charge="40.00",
                status="pending",
            )
            OrderItem.objects.create(order=order, product=self.product, quantity=1)
            self.orders.append(order.pk)

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_cancellations_restore_both_reservations(self):
        start = Barrier(len(self.orders))

        def cancel(order_id):
            close_old_connections()
            try:
                start.wait(timeout=5)
                transition_order_status(order_id, "cancelled")
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(self.orders)) as executor:
            list(executor.map(cancel, self.orders))

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 2)
        self.assertEqual(
            set(Order.objects.filter(pk__in=self.orders).values_list("status", flat=True)),
            {"cancelled"},
        )
