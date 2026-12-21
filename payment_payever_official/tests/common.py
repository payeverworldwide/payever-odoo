"""Shared fixtures for the payever tests."""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests.common import TransactionCase

from .. import const
from ..models import payment_provider as provider_module
from ..models.payment_provider import PaymentProviderPayever


class PayeverCommon(TransactionCase):
    """A configured payever provider, a customer and helpers to fake the API."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.currency = cls.env.ref('base.EUR')
        cls.currency.active = True
        cls.partner = cls.env['res.partner'].create({
            'name': 'Erika Mustermann',
            'email': 'erika@example.com',
            'street': 'Musterstrasse 12',
            'city': 'Berlin',
            'zip': '10115',
            'country_id': cls.env.ref('base.de').id,
        })
        cls.payment_method = cls.env.ref(f'{const.MODULE_NAME}.payment_method_payever')
        cls.provider = cls.env.ref(f'{const.MODULE_NAME}.payment_provider_payever')
        cls.provider.write({
            'state': 'test',
            'company_id': cls.env.company.id,
            'payever_client_id': 'client-id',
            'payever_client_secret': 'client-secret',
        })
        # Written apart: changing the credentials clears the stored token.
        cls.provider.write({
            'payever_access_token': 'stored-token',
            'payever_token_expires_at': fields.Datetime.now() + timedelta(hours=1),
        })

    def setUp(self):
        super().setUp()
        # Separate cursors (Registry.cursor()) must join the test transaction,
        # as they do for the HTTP tests, instead of opening real connections.
        if self.registry.test_cr is None:
            self.registry.enter_test_mode(self.cr)
            self.addCleanup(self.registry.leave_test_mode)
        provider_module._TOKEN_CACHE.clear()
        self.addCleanup(provider_module._TOKEN_CACHE.clear)

    # -------------------------------------------------------------------------
    # HELPERS
    # -------------------------------------------------------------------------

    def _create_tx(self, reference='S11651', amount=552.89, **values):
        """Return a draft payever transaction."""
        return self.env['payment.transaction'].create({
            'provider_id': self.provider.id,
            'payment_method_id': self.payment_method.id,
            'reference': reference,
            'amount': amount,
            'currency_id': self.currency.id,
            'partner_id': self.partner.id,
            'operation': 'online_redirect',
            **values,
        })

    @staticmethod
    def _create_response(payment_id, expires_in=timedelta(hours=1), **call):
        """Return a create-payment response as payever sends it."""
        expiry = fields.Datetime.now() + expires_in
        return {
            'call': {
                'id': payment_id,
                'status': 'new',
                'payment_details': {
                    'expirationTime': expiry.strftime('%Y-%m-%dT%H:%M:%S.123Z'),
                },
                **call,
            },
            'redirect_url': f'https://checkout.example/{payment_id}',
        }

    def _payment_data(self, tx, payment_id, status):
        """Return a retrieve-payment ``result`` object for *tx*."""
        return {
            'id': payment_id,
            'status': status,
            'reference': tx.reference,
            'amount': tx.amount,
            'total': tx.amount,
            'currency': tx.currency_id.name,
        }

    def _record_created_payment(self, tx, payment_id):
        """Record *payment_id* as created by this module for *tx*'s reference."""
        return self.env['payever.payment.request'].create({
            'provider_id': tx.provider_id.id,
            'reference': tx.reference,
            'fingerprint': 'earlier-attempt',
            'payever_payment_id': payment_id,
            'redirect_url': f'https://checkout.example/{payment_id}',
        })

    def _patch_api(self, method, **kwargs):
        """Patch a provider method that calls the payever API."""
        return patch.object(PaymentProviderPayever, method, autospec=True, **kwargs)
