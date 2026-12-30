import json
from datetime import timedelta

import requests
from odoo import _, api, fields, models
from odoo.addons.payment import utils as payment_utils
from odoo.addons.payment.const import REPORT_REASONS_MAPPING
from odoo.addons.payment.logging import get_payment_logger
from odoo.exceptions import ValidationError
from odoo.tools.urls import urljoin

from .. import const, utils

_logger = get_payment_logger(__name__, const.SENSITIVE_KEYS)


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    code = fields.Selection(selection_add=[("modo", "MODO")], ondelete={"modo": "set default"})
    modo_username = fields.Char(
        string="Usuario MODO",
        required_if_provider="modo",
        copy=False,
        groups="base.group_system",
    )
    modo_password = fields.Char(
        string="Contraseña MODO",
        required_if_provider="modo",
        copy=False,
        groups="base.group_system",
    )
    modo_merchant_name = fields.Char(
        string="Nombre del comercio",
        help="Se envía en el header User-Agent de todos los requests (MODO rechaza los que no lo " "traen).",
        required_if_provider="modo",
        copy=False,
        groups="base.group_system",
    )
    modo_gateway = fields.Selection(
        string="Gateway",
        selection=const.GATEWAYS,
        default="decidir",
        help="Gateway al que está integrado el comercio. Define el monto mínimo de cada pago.",
        required_if_provider="modo",
    )
    modo_processor_code = fields.Char(
        string="Processor code",
        required_if_provider="modo",
        copy=False,
        help="Configuración del gateway informada por MODO (ej. P1019 en test para Decidir).",
        groups="base.group_system",
    )
    modo_cc_code_preset = fields.Selection(
        string="Condición de cuotas",
        selection=const.CC_CODE_PRESETS + [(const.CC_CODE_CUSTOM, "Otro (personalizado)")],
        default="1CSI",
        required_if_provider="modo",
        help="Cuotas que verá el comprador. Con interés (CCI) lo absorbe el comprador; sin "
        "interés (CSI) lo absorbe el comercio o el banco. Para otras combinaciones elegí "
        "'Otro (personalizado)'. Se puede variar por pedido sobrescribiendo "
        "`_modo_get_cc_code` en la transacción.",
    )
    modo_cc_code_custom = fields.Char(
        string="cc_code personalizado",
        copy=False,
        help="Código de cuota + CSI o CCI; varias opciones se encadenan con guion. Ej: "
        "3CSI-6CSI-9CSI-12CSI. Ver la planilla de condiciones comerciales de MODO.",
    )
    modo_cc_code = fields.Char(
        string="cc_code",
        compute="_compute_modo_cc_code",
        help="cc_code que se envía a MODO en cada payment request.",
    )
    # Token cacheado (dura una semana, límite de 10 pedidos cada 10 minutos).
    modo_access_token = fields.Char(copy=False, groups="base.group_system")
    modo_access_token_expiry = fields.Datetime(copy=False, groups="base.group_system")
    # JWKS cacheadas para verificar la firma de los webhooks.
    modo_jwks = fields.Text(copy=False, groups="base.group_system")
    modo_jwks_date = fields.Datetime(copy=False, groups="base.group_system")

    # === COMPUTE METHODS === #

    def _compute_feature_support_fields(self):
        """Override of `payment` to enable additional features."""
        super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == "modo").update(
            {
                "support_refund": "partial",
            }
        )

    @api.depends("modo_cc_code_preset", "modo_cc_code_custom")
    def _compute_modo_cc_code(self):
        for provider in self:
            if provider.modo_cc_code_preset == const.CC_CODE_CUSTOM:
                provider.modo_cc_code = (provider.modo_cc_code_custom or "").strip().upper()
            else:
                provider.modo_cc_code = provider.modo_cc_code_preset or False

    def _get_supported_currencies(self):
        """Override of `payment` to return only ARS."""
        supported_currencies = super()._get_supported_currencies()
        if self.code == "modo":
            supported_currencies = supported_currencies.filtered(lambda c: c.name in const.SUPPORTED_CURRENCIES)
        return supported_currencies

    def _get_default_payment_method_codes(self):
        """Override of `payment` to return the default payment method codes."""
        self.ensure_one()
        if self.code != "modo":
            return super()._get_default_payment_method_codes()
        return const.DEFAULT_PAYMENT_METHOD_CODES

    # === CONSTRAINTS === #

    @api.constrains("modo_cc_code_preset", "modo_cc_code_custom")
    def _check_modo_cc_code(self):
        for provider in self.filtered(lambda p: p.code == "modo"):
            if provider.modo_cc_code_preset != const.CC_CODE_CUSTOM:
                continue
            custom = (provider.modo_cc_code_custom or "").strip()
            if not custom or " " in custom:
                raise ValidationError(_("Ingresá el cc_code personalizado (sin espacios), por ejemplo 3CSI-6CSI."))

    # === CRUD METHODS === #

    def write(self, vals):
        """Override to drop the cached token and signing keys when the environment changes.

        Preprod and production have different keys: the ones cached in test mode must never
        verify a webhook once the provider goes live, and the other way around.
        """
        if "is_live" in vals:
            changed = self.filtered(lambda p: p.code == "modo" and p.is_live != vals["is_live"])
            res = super().write(vals)
            changed.sudo().write(
                {
                    "modo_access_token": False,
                    "modo_access_token_expiry": False,
                    "modo_jwks": False,
                    "modo_jwks_date": False,
                }
            )
            return res
        return super().write(vals)

    # === ACTIONS === #

    def _get_reset_values(self):
        """Override of `payment` to supply the provider-specific credential values to reset."""
        if self.code != "modo":
            return super()._get_reset_values()
        return {
            "modo_username": None,
            "modo_password": None,
            "modo_access_token": None,
            "modo_access_token_expiry": None,
            "modo_jwks": None,
            "modo_jwks_date": None,
        }

    def action_modo_check_credentials(self):
        """Verificar credenciales: pide un token nuevo a MODO."""
        self.ensure_one()
        self._modo_fetch_access_token(force=True)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "success",
                "message": _("Credenciales verificadas correctamente."),
                "next": {"type": "ir.actions.act_window_close"},
            },
        }

    # === BUSINESS METHODS === #

    @api.model
    def _find_available_providers(self, *args, is_validation=False, report=None, **kwargs):
        """Override of `payment` to filter out MODO for validation operations (no tokenization)."""
        providers = super()._find_available_providers(*args, is_validation=is_validation, report=report, **kwargs)
        if is_validation:
            unfiltered = providers
            providers = providers.filtered(lambda p: p.code != "modo")
            payment_utils.add_to_report(
                report,
                unfiltered - providers,
                available=False,
                reason=REPORT_REASONS_MAPPING["validation_not_supported"],
            )
        return providers

    def _modo_get_environment(self):
        """Return 'enabled' (producción) o 'test' (preproducción)."""
        self.ensure_one()
        return "enabled" if self.is_live else "test"

    def _modo_get_site_url(self):
        self.ensure_one()
        return const.SITE_URLS[self._modo_get_environment()]

    def _modo_fetch_access_token(self, force=False):
        """Return a valid access token, reusing the cached one while it's not expired.

        :raise ValidationError: If the token can not be fetched.
        """
        self.ensure_one()
        if (
            not force
            and self.modo_access_token
            and self.modo_access_token_expiry
            and self.modo_access_token_expiry > fields.Datetime.now()
        ):
            return self.modo_access_token
        response = self._send_api_request(
            "POST",
            "/v2/stores/companies/token",
            json={"username": self.modo_username, "password": self.modo_password},
            skip_auth=True,
        )
        expires_in = int(response.get("expires_in") or 0)
        expiry = fields.Datetime.now() + timedelta(seconds=expires_in, days=-const.TOKEN_RENEWAL_MARGIN_DAYS)
        self.sudo().write(
            {
                "modo_access_token": response["access_token"],
                "modo_access_token_expiry": expiry,
            }
        )
        return response["access_token"]

    def _modo_get_jwks(self, kid=None):
        """Return the cached JWKS, downloading them when missing or when `kid` is unknown.

        The download is rate limited so that webhooks with a forged `kid` can't trigger requests.
        """
        self.ensure_one()
        jwks = json.loads(self.modo_jwks) if self.modo_jwks else None
        known = jwks and (kid is None or any(k.get("kid") == kid for k in jwks.get("keys", [])))
        if known:
            return jwks
        last = self.modo_jwks_date
        if last and last > fields.Datetime.now() - timedelta(seconds=const.JWKS_REFRESH_MIN_SECONDS):
            return jwks or {"keys": []}
        jwks = self._send_api_request("GET", "/v2/payment-requests/.well-known/jwks.json")
        self.sudo().write(
            {
                "modo_jwks": json.dumps(jwks),
                "modo_jwks_date": fields.Datetime.now(),
            }
        )
        return jwks

    def _modo_verify_webhook(self, body):
        """Verify the JWS signature of a webhook body.

        :param dict body: The full webhook body, including `signature`.
        :return: Whether the signature is valid and its payload matches the body.
        :rtype: bool
        """
        self.ensure_one()
        body = dict(body)
        jws = body.pop("signature", None)
        if not isinstance(jws, dict):
            return False
        try:
            payload = utils.verify_jws(jws, self._modo_get_jwks(utils.get_jws_kid(jws)))
        except (ValueError, KeyError, TypeError) as error:
            _logger.warning("Firma de webhook MODO inválida: %s", error)
            return False
        return payload == body

    # === REQUEST HELPERS === #

    def _send_api_request(self, method, endpoint, *, params=None, data=None, json=None, reference=None, **kwargs):
        """Override of `payment` to connect to MODO with TLS 1.3 only.

        MODO's firewall rejects the default TLS handshake of Python 3.14 with OpenSSL 3.5, and the
        core method doesn't allow setting the transport.
        """
        if self.code != "modo":
            return super()._send_api_request(
                method, endpoint, params=params, data=data, json=json, reference=reference, **kwargs
            )
        self.ensure_one()
        url = self._build_request_url(endpoint, **kwargs)
        payload = params or data or json
        headers = self._build_request_headers(method, endpoint, payload, **kwargs)
        self._log_request(method, url, payload, reference=reference)
        try:
            with requests.Session() as session:
                session.mount("https://", utils.TLS13Adapter())
                response = session.request(
                    method, url, params=params, data=data, json=json, headers=headers, timeout=10
                )
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            raise ValidationError(_("No se pudo establecer la conexión con MODO.")) from None
        self._log_response(response, reference=reference)
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError:
            raise ValidationError(_("MODO rechazó el pedido.\n%s", self._parse_response_error(response))) from None
        return self._parse_response_content(response, **kwargs)

    def _build_request_url(self, endpoint, **kwargs):
        """Override of `payment` to build the request URL."""
        if self.code != "modo":
            return super()._build_request_url(endpoint, **kwargs)
        return urljoin(const.API_URLS[self._modo_get_environment()], endpoint)

    def _build_request_headers(self, method, endpoint, payload, *, skip_auth=False, **kwargs):
        """Override of `payment` to build the request headers."""
        if self.code != "modo":
            return super()._build_request_headers(method, endpoint, payload, **kwargs)
        headers = {"User-Agent": self.modo_merchant_name or self.company_id.name}
        if not skip_auth:
            headers["Authorization"] = f"Bearer {self._modo_fetch_access_token()}"
        return headers

    def _parse_response_error(self, response):
        """Override of `payment` to parse the error message."""
        if self.code != "modo":
            return super()._parse_response_error(response)
        try:
            data = response.json()
        except ValueError:
            return response.text
        return data.get("message") or data.get("error") or json.dumps(data)
