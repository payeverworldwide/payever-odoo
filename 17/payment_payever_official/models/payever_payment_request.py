"""Record of the payever payments created for a transaction reference.

Odoo replays a whole HTTP request when its transaction hits a serialization
failure or a deadlock at commit. The replay rolls back the Odoo transaction,
but not the payment that was already created at payever, so a replayed
checkout would create a second payever payment under the same reference.
Every created payment is therefore recorded here in a separate, committed
cursor, and a replay reuses it instead of calling POST /api/v3/payment again.
The record also tells a payment this module created for a reference, but that
the transaction is no longer tied to, apart from a payment payever created
later in its own checkout.

Only what is needed for that is kept: no customer data from the response.
"""
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

import psycopg2

from odoo import SUPERUSER_ID, api, fields, models
from odoo.modules.registry import Registry

_logger = logging.getLogger(__name__)

# How long a created payment may be handed out again for the same payload. A
# request replay happens within seconds; anything later is a new checkout.
REUSE_WINDOW = timedelta(minutes=10)
# Do not hand out a payment that payever expires this soon.
EXPIRY_MARGIN = timedelta(minutes=5)
# How long records are kept before the autovacuum removes them: well past the
# expiry notification of an abandoned payment (about an hour after creation).
RETENTION = timedelta(days=7)


class PayeverPaymentRequest(models.Model):
    """One POST /api/v3/payment call that payever answered with a payment."""

    _name = 'payever.payment.request'
    _description = 'payever Payment Request'
    _order = 'id desc'
    _rec_name = 'reference'

    provider_id = fields.Many2one(
        'payment.provider', required=True, ondelete='cascade', index=True, readonly=True,
    )
    reference = fields.Char(required=True, index=True, readonly=True)
    fingerprint = fields.Char(
        required=True, readonly=True,
        help='SHA-256 of the request payload: a payment is only reused for the same payload.',
    )
    payever_payment_id = fields.Char(string='payever Payment ID', readonly=True)
    redirect_url = fields.Char(string='Checkout URL', readonly=True)
    expires_at = fields.Datetime(readonly=True)

    @api.model
    def _payever_fingerprint(self, payload):
        """Return a stable hash of a create-payment payload."""
        data = json.dumps(payload, sort_keys=True, default=str, separators=(',', ':'))
        return hashlib.sha256(data.encode()).hexdigest()

    @api.model
    def _payever_find_reusable(self, provider, reference, fingerprint):
        """Return the create-payment result to reuse for this payload, or None.

        Read through a separate cursor so that a payment recorded by an earlier
        attempt is found even when the current transaction's snapshot is older.
        The result holds the payment ID and checkout URL, in the shape of a
        create-payment response.
        """
        if not reference:
            return None
        now = fields.Datetime.now()
        try:
            with Registry(self.env.cr.dbname).cursor() as cr:
                request_sudo = api.Environment(cr, SUPERUSER_ID, {})[self._name].search([
                    ('provider_id', '=', provider.id),
                    ('reference', '=', reference),
                    ('fingerprint', '=', fingerprint),
                    ('create_date', '>=', now - REUSE_WINDOW),
                ], limit=1)
                if not request_sudo:
                    return None
                if request_sudo.expires_at and request_sudo.expires_at <= now + EXPIRY_MARGIN:
                    return None
                return {
                    'call': {'id': request_sudo.payever_payment_id},
                    'redirect_url': request_sudo.redirect_url,
                }
        except psycopg2.Error as exc:
            _logger.warning(
                'payever: could not look up earlier payments of %s: %s', reference, exc
            )
            return None

    @api.model
    def _payever_record(self, provider, reference, fingerprint, result):
        """Commit the create-payment *result* in a separate cursor.

        The record must survive a rollback of the current transaction, which is
        exactly when it is needed.
        """
        if not reference:
            return
        call = result.get('call') or {}
        try:
            with Registry(self.env.cr.dbname).cursor() as cr:
                api.Environment(cr, SUPERUSER_ID, {})[self._name].create({
                    'provider_id': provider.id,
                    'reference': reference,
                    'fingerprint': fingerprint,
                    'payever_payment_id': call.get('id') or result.get('id'),
                    'redirect_url': result.get('redirect_url'),
                    'expires_at': self._payever_parse_expiry(result),
                })
        except psycopg2.Error as exc:
            _logger.warning(
                'payever: could not record payment created for %s: %s', reference, exc
            )

    @api.model
    def _payever_was_created_for(self, provider, reference, payment_id):
        """Return whether this module created payment *payment_id* for *reference*."""
        return bool(payment_id and reference and self.sudo().search_count([
            ('provider_id', '=', provider.id),
            ('reference', '=', reference),
            ('payever_payment_id', '=', payment_id),
        ], limit=1))

    @api.model
    def _payever_parse_expiry(self, result):
        """Return payever's expiration time of a created payment as naive UTC, or False."""
        details = (result.get('call') or {}).get('payment_details') or {}
        value = details.get('expirationTime') or details.get('expiration_time')
        if not value or not isinstance(value, str):
            return False
        try:
            moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return False
        if moment.tzinfo:
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
        return moment

    @api.autovacuum
    def _gc_payever_payment_requests(self):
        """Remove records that are past any possible reuse."""
        self.sudo().search([
            ('create_date', '<', fields.Datetime.now() - RETENTION),
        ]).unlink()
