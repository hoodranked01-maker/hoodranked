import csv
import io
import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase
from django.template.loader import render_to_string

from orders.admin import OrderAdmin
from orders.models import Order
from orders.views import get_shipping_rates, process_checkout


class SuccessfulOrdersExportTests(SimpleTestCase):
    def test_csv_export_includes_all_paid_orders_with_requested_fields(self):
        request = RequestFactory().post("/admin/orders/order/")
        paid_orders = [
            ("Test Customer", "HR-123", "08012345678"),
            ("Another Customer", "HR-456", "+2348012345678"),
        ]

        with patch("orders.admin.Order.objects.filter") as filter_orders:
            filter_orders.return_value.order_by.return_value.values_list.return_value = paid_orders
            response = OrderAdmin(Order, admin.site).export_all_successful_orders_csv(
                request,
                Mock(),
            )

        self.assertEqual(
            list(csv.reader(io.StringIO(response.content.decode("utf-8")))),
            [
                ["Name", "Order ID", "Phone Number"],
                *[list(order) for order in paid_orders],
            ],
        )
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="successful_orders.csv"',
        )
        filter_orders.assert_called_once_with(payment_status="paid")
        filter_orders.return_value.order_by.assert_called_once_with("-created_at")
        filter_orders.return_value.order_by.return_value.values_list.assert_called_once_with(
            "name",
            "order_id",
            "phone",
        )


class ShippingModeTests(SimpleTestCase):
    def setUp(self):
        self.request_factory = RequestFactory()
        self.shipping_data = {
            "full_name": "Test Customer",
            "email": "customer@example.com",
            "phone": "08012345678",
            "address": "1 Test Street",
            "city": "Test City",
            "cart_items": [{"variant_id": 1, "quantity": 1}],
        }

    def test_inactive_flag_returns_flat_rates_without_calling_shipbubble(self):
        for state, expected_fee in (
            (" oyo ", 4000),
            ("Oyo State", 4000),
            ("Lagos", 6000),
            ("Federal Capital Territory", 9000),
        ):
            with self.subTest(state=state):
                request_data = {**self.shipping_data, "state": state}
                request = self.request_factory.post(
                    "/orders/shipping-rates/",
                    data=json.dumps(request_data),
                    content_type="application/json",
                )

                with (
                    patch("orders.views.flag_is_active", return_value=False),
                    patch("orders.views.validate_address") as validate_address,
                    patch("orders.views.fetch_rates") as fetch_rates,
                ):
                    response = get_shipping_rates(request)

                self.assertEqual(response.status_code, 200)
                rate = json.loads(response.content)["couriers"][0]
                self.assertEqual(rate["courier_name"], "Standard shipping")
                self.assertEqual(rate["total"], expected_fee)
                validate_address.assert_not_called()
                fetch_rates.assert_not_called()

    def test_active_flag_keeps_using_shipbubble_rates(self):
        variant = SimpleNamespace(
            product=SimpleNamespace(name="Test product", weight=0.5, price=Decimal("1000")),
            size="M",
            additional_price=Decimal("0"),
        )
        request = self.request_factory.post(
            "/orders/shipping-rates/",
            data=json.dumps({**self.shipping_data, "state": "Lagos"}),
            content_type="application/json",
        )

        with (
            patch("orders.views.flag_is_active", return_value=True),
            patch("orders.views.Variant.objects.select_related") as select_related,
            patch(
                "orders.views.validate_address",
                return_value={"address_code": 123, "formatted_address": "Validated address"},
            ) as validate_address,
            patch(
                "orders.views.fetch_rates",
                return_value={"request_token": "shipbubble-token", "couriers": []},
            ) as fetch_rates,
        ):
            select_related.return_value.get.return_value = variant
            response = get_shipping_rates(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.content)["request_token"],
            "shipbubble-token",
        )
        validate_address.assert_called_once()
        fetch_rates.assert_called_once()

    def test_checkout_recalculates_flat_fee_and_clears_shipbubble_fields(self):
        variant = SimpleNamespace(
            product=SimpleNamespace(price=Decimal("1000")),
            additional_price=Decimal("0"),
            size="M",
        )
        order = SimpleNamespace(
            total_price=Decimal("9000"),
            email="customer@example.com",
            reference="test-reference",
            order_id="HR-TEST",
            name="Test Customer",
            phone="08012345678",
            save=Mock(),
        )
        checkout_data = {
            **self.shipping_data,
            "cart_items": [{"variant_id": 1, "quantity": 1, "price": "1000"}],
            "state": "Lagos",
            "service_fee": 2000,
            "shipping_fee": 1,
            "shipping_courier": "Fake courier",
            "request_token": "fake-token",
            "service_code": "fake-service",
            "courier_id": "fake-courier",
            "receiver_address_code": 123,
        }
        request = self.request_factory.post(
            "/checkout/process/",
            data=json.dumps(checkout_data),
            content_type="application/json",
        )
        request.user = AnonymousUser()

        with (
            patch("orders.views.flag_is_active", return_value=False),
            patch("orders.views.Variant.objects.select_related") as select_related,
            patch("orders.views.Order.objects.create", return_value=order) as create_order,
            patch("orders.views.OrderItem.objects.create"),
            patch("orders.views.requests.post") as paystack_request,
        ):
            select_related.return_value.get.return_value = variant
            paystack_request.return_value.json.return_value = {
                "status": True,
                "data": {"authorization_url": "https://paystack.example/checkout"},
            }
            response = process_checkout(request)

        self.assertEqual(response.status_code, 200)
        order_fields = create_order.call_args.kwargs
        self.assertEqual(order_fields["shipping_fee"], Decimal("6000"))
        self.assertEqual(order_fields["total_price"], Decimal("9000"))
        self.assertEqual(order_fields["shipping_courier"], "Standard shipping")
        self.assertEqual(order_fields["shipbubble_request_token"], "")
        self.assertEqual(order_fields["shipbubble_service_code"], "")
        self.assertEqual(order_fields["shipbubble_courier_id"], "")
        self.assertIsNone(order_fields["receiver_address_code"])


class OrderConfirmationEmailTests(SimpleTestCase):
    def setUp(self):
        order = SimpleNamespace(
            order_id="HR-123",
            name="Test Customer",
            email="customer@example.com",
            phone="08012345678",
            address="12 Example Road",
            city="Ibadan",
            state="Oyo",
            postal_code="200001",
            created_at=datetime(2026, 12, 1, 12, 30, tzinfo=timezone.utc),
            get_payment_status_display="Paid",
            get_status_display="Processing",
            reference="PAY-123",
            total_price=Decimal("17000"),
            service_fee=2000,
            shipping_fee=6000,
            shipping_courier="Standard shipping",
            coupon=SimpleNamespace(code="WELCOME10", kind="percent"),
            discount_amount=Decimal("1000"),
            tracking_code="TRACK-123",
            tracking_url="https://tracking.example/TRACK-123",
        )
        item = SimpleNamespace(
            product=SimpleNamespace(name="Hoodie"),
            variant=SimpleNamespace(size="XL"),
            price=Decimal("5000"),
            quantity=2,
            subtotal=Decimal("10000"),
        )
        self.context = {
            "order": order,
            "order_items": [item],
            "subtotal": Decimal("10000"),
            "site_url": "https://www.hoodranked.com/",
            "tracking_page_url": "https://www.hoodranked.com/track-order/?order_id=HR-123",
        }

    def test_html_confirmation_includes_items_payment_and_delivery_details(self):
        email = render_to_string(
            "account/email/order_confirmation.html",
            self.context,
        )

        for detail in (
            "HOODRANKED",
            "#HR-123",
            "Hoodie",
            "Size XL",
            "₦10,000",
            "₦17,000",
            "WELCOME10",
            "12 Example Road",
            "customer@example.com",
            "TRACK-123",
            "https://www.hoodranked.com/track-order/?order_id=HR-123",
        ):
            with self.subTest(detail=detail):
                self.assertIn(detail, email)

    def test_plain_text_confirmation_includes_items_and_totals(self):
        email = render_to_string(
            "account/email/order_confirmation.txt",
            self.context,
        )

        for detail in (
            "#HR-123",
            "Hoodie",
            "2 × ₦5,000 = ₦10,000",
            "Items subtotal: ₦10,000",
            "Total paid: ₦17,000",
            "12 Example Road",
            "PAY-123",
            "TRACK-123",
        ):
            with self.subTest(detail=detail):
                self.assertIn(detail, email)
