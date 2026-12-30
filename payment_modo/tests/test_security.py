import json
from unittest.mock import patch
from urllib.parse import urlencode

import requests
from odoo.addons.payment.controllers.payment_status import PaymentStatus
from odoo.addons.payment.tests.http_common import PaymentHttpCommon
from odoo.exceptions import ValidationError
from odoo.fields import Datetime
from odoo.tests import tagged
from odoo.tools import mute_logger

from .. import const


@tagged("post_install", "-at_install")
class TestModoSecurity(PaymentHttpCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.currency = cls._enable_currency("ARS")
        cls.provider = cls._prepare_provider(
            "modo",
            update_values={
                "modo_username": "user",
                "modo_password": "pass",
                "modo_merchant_name": "Tienda",
                "modo_processor_code": "P1019",
            },
        )
        cls.amount = 1000.0

    def setUp(self):
        super().setUp()
        self._disable_process_patcher()

    def _post_webhook(self, body):
        url = self._build_url(const.WEBHOOK_ROUTE)
        with patch.object(type(self.provider), "_modo_verify_webhook", return_value=True):
            self._make_json_request(url, data=dict(body, signature={}))
        self._run_processing()

    def _create_paid_request(self):
        tx = self._create_transaction("redirect")
        return self._update_transaction(tx, provider_reference="pr-1")

    @mute_logger("odoo.addons.payment_modo.controllers.main", "odoo.addons.payment.models.payment_transaction")
    def test_webhook_is_bound_to_the_payment_request(self):
        tx = self._create_paid_request()
        own_id = tx._modo_get_external_id(tx.reference)

        # Same order reference, but another payment request (e.g. paid in a train copy).
        self._post_webhook({"id": "pr-other", "message": tx.reference, "status": "ACCEPTED"})
        self.assertEqual(tx.state, "draft")

        # Right payment request id, but created by another database.
        self._post_webhook({"id": "pr-1", "external_intention_id": f"deadbeef-{tx.reference}", "status": "ACCEPTED"})
        self.assertEqual(tx.state, "draft")

        # A list would turn the '=' search into 'in'.
        self._post_webhook({"id": ["pr-other", "pr-1"], "external_intention_id": own_id, "status": "ACCEPTED"})
        self.assertEqual(tx.state, "draft")

        self._post_webhook({"id": "pr-1", "external_intention_id": own_id, "status": "ACCEPTED"})
        self.assertEqual(tx.state, "done")

    def test_message_is_not_a_reference(self):
        tx = self._create_paid_request()
        txs = self.env["payment.transaction"]
        with mute_logger("odoo.addons.payment.models.payment_transaction"):
            self.assertFalse(txs._search_by_reference("modo", {"message": tx.reference}))
            self.assertFalse(txs._search_by_reference("modo", {"external_intention_id": f"deadbeef-{tx.reference}"}))

    @mute_logger("odoo.addons.payment_modo.models.payment_transaction")
    def test_refunded_status_does_not_confirm_a_payment(self):
        tx = self._create_paid_request()
        for status in const.TRANSACTION_STATUS_MAPPING["refunded"]:
            tx._record({"reference": tx.reference, "id": "pr-1", "status": status})
            self._run_processing()
            self.assertNotEqual(tx.state, "done")

    @mute_logger("odoo.addons.payment_modo.models.payment_transaction")
    def test_refund_follows_modo_answer(self):
        source = self._create_paid_request()
        source.with_context(payment_safe_write=True)._set_done()
        for answer, state in (({}, "pending"), ({"status": "REJECTED"}, "error"), ({"status": "ACCEPTED"}, "done")):
            refund = source._create_child_transaction(source.amount, is_refund=True)
            with patch.object(type(refund), "_send_api_request", return_value=answer):
                refund._send_refund_request()
            self._run_processing()
            self.assertEqual(refund.state, state, f"MODO answered {answer}")

    @mute_logger("odoo.addons.payment_modo.controllers.main")
    def test_error_return_does_not_wait_for_the_processing(self):
        """The redirection follows MODO's answer: the cron has not processed the transaction yet."""
        for answer, location in (
            ({"status": "REJECTED"}, "/shop/payment?modo_error=rejected"),
            ({"status": "CREATED"}, "/shop/payment?modo_error=abandoned"),
            ({"status": "SCANNED"}, "/shop/payment?modo_error=abandoned"),
            ({"status": "PROCESSING"}, "/payment/status"),
            ({"status": "ACCEPTED"}, "/payment/status"),
            (ValidationError("No data"), "/shop/payment?modo_error=abandoned"),
        ):
            with self.subTest(answer=answer):
                reference = f"modo-{location}-{answer}"
                tx = self._create_transaction("redirect", reference=reference, landing_route="/shop/payment/validate")
                self._update_transaction(tx, provider_reference="pr-1")
                url = self._build_url(const.RETURN_ERROR_ROUTE)
                with patch.object(type(tx), "_send_api_request", side_effect=[answer]):
                    response = self.url_open(f"{url}?{urlencode({'ref': reference})}", allow_redirects=False)
                self.assertEqual(tx.state, "draft")
                self.assertTrue(response.headers["Location"].endswith(location), response.headers["Location"])

    @mute_logger("odoo.addons.payment_modo.controllers.main")
    def test_error_return_keeps_a_queued_confirmation(self):
        tx = self._create_transaction("redirect", landing_route="/shop/payment/validate")
        self._update_transaction(tx, provider_reference="pr-1")
        tx._record({"reference": tx.reference, "status": "ACCEPTED"})
        url = f"{self._build_url(const.RETURN_ERROR_ROUTE)}?{urlencode({'ref': tx.reference})}"
        with patch.object(type(tx), "_send_api_request", return_value={"status": "PROCESSING"}):
            response = self.url_open(url, allow_redirects=False)
        self.assertTrue(response.headers["Location"].endswith("/payment/status"), response.headers["Location"])
        self._run_processing()
        self.assertEqual(tx.state, "done")

    @mute_logger("odoo.addons.payment_modo.controllers.main")
    def test_success_return_without_data_is_pending_only_for_its_customer(self):
        tx = self._create_paid_request()
        url = f"{self._build_url(const.RETURN_SUCCESS_ROUTE)}?{urlencode({'ref': tx.reference})}"
        for monitored_tx_id, answer, state in (
            (False, ValidationError("No data"), "draft"),
            (False, {"status": "SCANNED"}, "draft"),
            (tx.id, {"status": "SCANNED"}, "pending"),
        ):
            self.authenticate(None, None, session_extra={PaymentStatus.MONITORED_TX_ID_KEY: monitored_tx_id})
            with patch.object(type(tx), "_send_api_request", side_effect=[answer]):
                self.url_open(url, allow_redirects=False)
            self._run_processing()
            self.assertEqual(tx.state, state)
        self._post_webhook(
            {"id": "pr-1", "external_intention_id": tx._modo_get_external_id(tx.reference), "status": "ACCEPTED"}
        )
        self.assertEqual(tx.state, "done")

    def test_live_mode_change_drops_token_and_signing_keys(self):
        self.provider.sudo().write(
            {
                "modo_access_token": "token",
                "modo_access_token_expiry": Datetime.now(),
                "modo_jwks": json.dumps({"keys": [{"kid": "preprod"}]}),
                "modo_jwks_date": Datetime.now(),
            }
        )
        self.provider.is_live = True
        self.assertFalse(self.provider.modo_access_token)
        self.assertFalse(self.provider.modo_jwks)
        self.assertFalse(self.provider.modo_jwks_date)

    def test_credentials_and_personal_data_are_not_logged(self):
        def send(session, request, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response._content = b'{"access_token": "secret-token", "expires_in": 604800}'
            response.request, response.url = request, request.url
            return response

        self.provider.modo_password = "secret-password"
        with (
            patch.object(requests.Session, "send", send),
            self.assertLogs("odoo.addons.payment.models.payment_provider", "INFO") as api_logs,
        ):
            self.provider._modo_fetch_access_token(force=True)
        self.assertEqual(self.provider.modo_access_token, "secret-token")

        tx = self._create_paid_request()
        body = {
            "id": "pr-1",
            "status": "ACCEPTED",
            "transaction_data": {"first_name": "secret-name", "dni": "secret-dni", "last_digits": "secret-digits"},
            "signature": {"payload": "secret-payload"},
        }
        with (
            patch.object(type(self.provider), "_modo_verify_webhook", return_value=True),
            self.assertLogs("odoo.addons.payment_modo.controllers.main", "INFO") as webhook_logs,
        ):
            self._make_json_request(self._build_url(const.WEBHOOK_ROUTE), data=body)
        output = "\n".join(api_logs.output + webhook_logs.output)
        self.assertIn("[REDACTED]", output)
        self.assertIn(tx.provider_reference, output)
        self.assertNotIn("secret-", output)
