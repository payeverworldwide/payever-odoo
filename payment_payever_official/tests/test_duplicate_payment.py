"""Regression tests for duplicate payever payments under one reference.

A refreshed OAuth token used to be written on the provider in the checkout's
own transaction as well as in a separate cursor. The second write failed at
commit with a serialization error, Odoo replayed the request, and the replay
created a second payever payment. The first one expired an hour later and its
failure notification cancelled the order.
"""
import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from ..controllers.main import PayeverController
from ..models import payever_payment_request
from ..models import payment_provider as provider_module
from .common import PayeverCommon

TOKEN_FIELDS = {'payever_access_token', 'payever_token_expires_at'}


def _token_response(token='fresh-token', expires_in=3600):
    response = MagicMock()
    response.json.return_value = {'access_token': token, 'expires_in': expires_in}
    return response


@tagged('post_install', '-at_install')
class TestPayeverAccessToken(PayeverCommon):
    """Token refresh must never write the provider in the current transaction."""

    def setUp(self):
        super().setUp()
        self.provider.payever_token_expires_at = fields.Datetime.now() - timedelta(minutes=1)
        self.provider.flush_recordset()

    def _spy_provider_writes(self):
        """Record ``(cursor, field names)`` of every provider write."""
        writes = []
        provider_cls = type(self.env['payment.provider'])
        original_write = provider_cls.write

        def spy(records, vals):
            writes.append((records.env.cr, set(vals)))
            return original_write(records, vals)

        return writes, patch.object(provider_cls, 'write', spy)

    def test_refresh_writes_token_only_through_separate_cursor(self):
        writes, spy = self._spy_provider_writes()
        with spy, patch.object(
            provider_module.requests, 'post', return_value=_token_response()
        ) as post:
            token = self.provider._payever_get_access_token()

        self.assertEqual(token, 'fresh-token')
        post.assert_called_once()
        own = [fields_ for cr, fields_ in writes if cr is self.env.cr and fields_ & TOKEN_FIELDS]
        separate = [fields_ for cr, fields_ in writes if cr is not self.env.cr]
        self.assertFalse(own, 'the token must not be written in the request transaction')
        self.assertEqual(separate, [TOKEN_FIELDS])

        # The separate cursor did persist it.
        self.provider.invalidate_recordset()
        self.assertEqual(self.provider.payever_access_token, 'fresh-token')

    def test_refreshed_token_is_reused_without_new_request(self):
        with patch.object(
            provider_module.requests, 'post', return_value=_token_response()
        ) as post:
            first = self.provider._payever_get_access_token()
            second = self.provider._payever_get_access_token()
        self.assertEqual((first, second), ('fresh-token', 'fresh-token'))
        post.assert_called_once()

    def test_valid_stored_token_is_used(self):
        self.provider.payever_token_expires_at = fields.Datetime.now() + timedelta(hours=1)
        with patch.object(provider_module.requests, 'post') as post:
            self.assertEqual(self.provider._payever_get_access_token(), 'stored-token')
        post.assert_not_called()

    def test_token_due_for_refresh_is_not_used(self):
        self.provider.payever_token_expires_at = fields.Datetime.now() + timedelta(minutes=4)
        with patch.object(
            provider_module.requests, 'post', return_value=_token_response()
        ) as post:
            self.assertEqual(self.provider._payever_get_access_token(), 'fresh-token')
        post.assert_called_once()

    def test_client_change_drops_stored_and_cached_token(self):
        with patch.object(
            provider_module.requests, 'post',
            side_effect=[_token_response('token-a'), _token_response('token-b')],
        ) as post:
            self.assertEqual(self.provider._payever_get_access_token(), 'token-a')
            self.provider.payever_client_id = 'other-client'
            self.assertFalse(self.provider.payever_access_token)
            self.assertFalse(self.provider.payever_token_expires_at)
            self.assertEqual(self.provider._payever_get_access_token(), 'token-b')
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[1].kwargs['data']['client_id'], 'other-client')

    def test_secret_change_drops_stored_and_cached_token(self):
        with patch.object(
            provider_module.requests, 'post',
            side_effect=[_token_response('token-a'), _token_response('token-b')],
        ) as post:
            self.assertEqual(self.provider._payever_get_access_token(), 'token-a')
            self.provider.payever_client_secret = 'rotated-secret'
            self.assertEqual(self.provider._payever_get_access_token(), 'token-b')
        self.assertEqual(post.call_count, 2)

    def test_mode_change_drops_stored_and_cached_token(self):
        self.provider.payever_token_expires_at = fields.Datetime.now() + timedelta(hours=1)
        with patch.object(
            provider_module.requests, 'post', return_value=_token_response('live'),
        ) as post:
            self.provider.state = 'enabled'
            self.assertFalse(self.provider.payever_access_token)
            self.assertEqual(self.provider._payever_get_access_token(), 'live')
        post.assert_called_once()
        self.assertTrue(post.call_args.args[0].startswith(provider_module.const.LIVE_URL))

    def test_unrelated_change_keeps_token(self):
        self.provider.payever_token_expires_at = fields.Datetime.now() + timedelta(hours=1)
        self.provider.name = 'payever (renamed)'
        with patch.object(provider_module.requests, 'post') as post:
            self.assertEqual(self.provider._payever_get_access_token(), 'stored-token')
        post.assert_not_called()


@tagged('post_install', '-at_install')
class TestPayeverPaymentCreation(PayeverCommon):
    """A replayed checkout must reuse the payment instead of creating another."""

    def test_payment_id_is_stored_at_creation(self):
        tx = self._create_tx()
        with self._patch_api(
            '_payever_make_request', return_value=self._create_response('pay-1')
        ):
            values = tx._get_specific_rendering_values({})
        self.assertEqual(values, {'api_url': 'https://checkout.example/pay-1'})
        self.assertEqual(tx.payever_payment_id, 'pay-1')
        self.assertEqual(tx.provider_reference, 'pay-1')

    def test_replayed_checkout_reuses_created_payment(self):
        """The replay of a rolled-back checkout gets the first payment back."""
        with self._patch_api(
            '_payever_make_request',
            side_effect=[self._create_response('pay-1'), self._create_response('pay-2')],
        ) as make_request:
            first = self._create_tx()
            first._get_specific_rendering_values({})
            # The rollback removes the transaction; the replay creates it again.
            first.unlink()
            replay = self._create_tx()
            values = replay._get_specific_rendering_values({})

        make_request.assert_called_once()
        self.assertEqual(values, {'api_url': 'https://checkout.example/pay-1'})
        self.assertEqual(replay.payever_payment_id, 'pay-1')
        requests_ = self.env['payever.payment.request'].search([('reference', '=', 'S11651')])
        self.assertEqual(requests_.mapped('payever_payment_id'), ['pay-1'])

    def test_same_reference_with_other_payload_creates_new_payment(self):
        with self._patch_api(
            '_payever_make_request',
            side_effect=[self._create_response('pay-1'), self._create_response('pay-2')],
        ) as make_request:
            first = self._create_tx()
            first._get_specific_rendering_values({})
            first.unlink()
            changed = self._create_tx(amount=600.0)
            changed._get_specific_rendering_values({})
        self.assertEqual(make_request.call_count, 2)
        self.assertEqual(changed.payever_payment_id, 'pay-2')

    def test_other_reference_creates_new_payment(self):
        with self._patch_api(
            '_payever_make_request',
            side_effect=[self._create_response('pay-1'), self._create_response('pay-2')],
        ) as make_request:
            self._create_tx('S11651')._get_specific_rendering_values({})
            retry = self._create_tx('S11651-1')
            retry._get_specific_rendering_values({})
        self.assertEqual(make_request.call_count, 2)
        self.assertEqual(retry.payever_payment_id, 'pay-2')

    def test_payment_is_not_reused_after_reuse_window(self):
        with self._patch_api(
            '_payever_make_request',
            side_effect=[self._create_response('pay-1'), self._create_response('pay-2')],
        ) as make_request:
            first = self._create_tx()
            first._get_specific_rendering_values({})
            first.unlink()
            self.env.cr.execute(
                "UPDATE payever_payment_request SET create_date = create_date - %s",
                [payever_payment_request.REUSE_WINDOW + timedelta(seconds=1)],
            )
            later = self._create_tx()
            later._get_specific_rendering_values({})
        self.assertEqual(make_request.call_count, 2)
        self.assertEqual(later.payever_payment_id, 'pay-2')

    def test_payment_close_to_expiry_is_not_reused(self):
        with self._patch_api(
            '_payever_make_request',
            side_effect=[
                self._create_response('pay-1', expires_in=timedelta(minutes=2)),
                self._create_response('pay-2'),
            ],
        ) as make_request:
            first = self._create_tx()
            first._get_specific_rendering_values({})
            first.unlink()
            later = self._create_tx()
            later._get_specific_rendering_values({})
        self.assertEqual(make_request.call_count, 2)
        self.assertEqual(later.payever_payment_id, 'pay-2')

    def test_failed_creation_is_not_reused(self):
        failed = {'call': {'id': 'pay-1', 'status': 'failed'}, 'error_description': 'nope',
                  'redirect_url': 'https://checkout.example/pay-1'}
        payload = self._create_tx()._payever_prepare_payment_payload()
        # Called on the provider: ValidationError (and assertRaises) would roll
        # back what the test is about.
        with self._patch_api(
            '_payever_make_request', side_effect=[failed, self._create_response('pay-2')],
        ) as make_request:
            self.assertEqual(self.provider._payever_create_payment(payload), failed)
            result = self.provider._payever_create_payment(payload)
        self.assertEqual(make_request.call_count, 2)
        self.assertEqual(result['call']['id'], 'pay-2')
        self.assertEqual(
            self.env['payever.payment.request'].search(
                [('reference', '=', 'S11651')]).mapped('payever_payment_id'),
            ['pay-2'],
        )

    def test_response_without_checkout_url_is_not_reused(self):
        no_url = self._create_response('pay-1')
        del no_url['redirect_url']
        payload = self._create_tx()._payever_prepare_payment_payload()
        with self._patch_api(
            '_payever_make_request', side_effect=[no_url, self._create_response('pay-2')],
        ) as make_request:
            self.provider._payever_create_payment(payload)
            result = self.provider._payever_create_payment(payload)
        self.assertEqual(make_request.call_count, 2)
        self.assertEqual(result['redirect_url'], 'https://checkout.example/pay-2')

    def test_checkout_fails_without_checkout_url(self):
        no_url = self._create_response('pay-1')
        del no_url['redirect_url']
        with self._patch_api('_payever_make_request', return_value=no_url):
            with self.assertRaises(ValidationError):
                self._create_tx()._get_specific_rendering_values({})

    def test_reused_result_has_payment_id_and_checkout_url(self):
        payload = self._create_tx()._payever_prepare_payment_payload()
        with self._patch_api(
            '_payever_make_request', return_value=self._create_response('pay-1'),
        ) as make_request:
            self.provider._payever_create_payment(payload)
            reused = self.provider._payever_create_payment(payload)
        make_request.assert_called_once()
        self.assertEqual(
            reused, {'call': {'id': 'pay-1'}, 'redirect_url': 'https://checkout.example/pay-1'}
        )

    def test_recorded_request_keeps_no_customer_data(self):
        response = self._create_response('pay-1', iban='DE00 1234', customer_name='Erika')
        with self._patch_api('_payever_make_request', return_value=response):
            self._create_tx()._get_specific_rendering_values({})
        request = self.env['payever.payment.request'].search([('reference', '=', 'S11651')])
        self.assertEqual(len(request), 1)
        self.assertEqual(request.provider_id, self.provider)
        self.assertEqual(request.payever_payment_id, 'pay-1')
        self.assertEqual(request.redirect_url, 'https://checkout.example/pay-1')
        self.assertEqual(len(request.fingerprint), 64)
        self.assertTrue(request.expires_at > fields.Datetime.now())
        stored = json.dumps(request.read()[0], default=str)
        self.assertNotIn('DE00 1234', stored)
        self.assertNotIn('Erika', stored)

    def test_autovacuum_removes_old_requests(self):
        with self._patch_api(
            '_payever_make_request',
            side_effect=[self._create_response('pay-1'), self._create_response('pay-2')],
        ):
            self._create_tx('S1')._get_specific_rendering_values({})
            self._create_tx('S2')._get_specific_rendering_values({})
        requests_ = self.env['payever.payment.request'].search([('reference', 'in', ['S1', 'S2'])])
        old = requests_.filtered(lambda r: r.reference == 'S1')
        self.env.cr.execute(
            "UPDATE payever_payment_request SET create_date = create_date - %s WHERE id = %s",
            [payever_payment_request.RETENTION + timedelta(days=1), old.id],
        )
        requests_.invalidate_recordset()
        self.env['payever.payment.request']._gc_payever_payment_requests()
        self.assertEqual(requests_.exists().mapped('reference'), ['S2'])

    def test_fingerprint_ignores_key_order(self):
        Request = self.env['payever.payment.request']
        self.assertEqual(
            Request._payever_fingerprint({'a': 1, 'b': {'c': 2, 'd': 3}}),
            Request._payever_fingerprint({'b': {'d': 3, 'c': 2}, 'a': 1}),
        )
        self.assertNotEqual(
            Request._payever_fingerprint({'a': 1}), Request._payever_fingerprint({'a': 2})
        )

    def test_parse_expiry(self):
        parse = self.env['payever.payment.request']._payever_parse_expiry

        def result(value, key='expirationTime'):
            return {'call': {'payment_details': {key: value}}}

        self.assertEqual(
            parse(result('2026-12-18T17:23:39.467Z')),
            datetime(2026, 12, 18, 17, 23, 39, 467000),
        )
        self.assertEqual(
            parse(result('2026-12-18T18:23:39+01:00', 'expiration_time')),
            datetime(2026, 12, 18, 17, 23, 39),
        )
        self.assertFalse(parse(result('not a date')))
        self.assertFalse(parse(result(None)))
        self.assertFalse(parse({'call': {}}))
        self.assertFalse(parse({}))


@tagged('post_install', '-at_install')
class TestPayeverOtherPaymentStatus(PayeverCommon):
    """Status updates of another payment with the same reference are told apart."""

    def setUp(self):
        super().setUp()
        self.tx = self._create_tx(payever_payment_id='pay-2', provider_reference='pay-2')
        # pay-1: the payment of an earlier, abandoned attempt (the incident).
        self.orphan = self._record_created_payment(self.tx, 'pay-1')

    def _process(self, payment_id, status, tx=None):
        tx = tx or self.tx
        tx._payever_process_payment_data(self._payment_data(tx, payment_id, status))

    # Abandoned payments of earlier attempts

    def test_orphan_failure_does_not_cancel_authorized_transaction(self):
        self.tx._set_authorized()
        self._process('pay-1', 'STATUS_FAILED')
        self.assertEqual(self.tx.state, 'authorized')
        self.assertEqual(self.tx.payever_payment_id, 'pay-2')
        self.assertEqual(self.tx.provider_reference, 'pay-2')

    def test_orphan_failure_does_not_cancel_pending_transaction(self):
        self.tx._set_pending()
        self._process('pay-1', 'STATUS_FAILED')
        self.assertEqual(self.tx.state, 'pending')
        self.assertEqual(self.tx.payever_payment_id, 'pay-2')

    def test_orphan_status_does_not_touch_draft_transaction(self):
        for status in ('STATUS_NEW', 'STATUS_FAILED', 'STATUS_CANCELLED', 'STATUS_SOMETHING'):
            self._process('pay-1', status)
            self.assertEqual(self.tx.state, 'draft', status)
            self.assertEqual(self.tx.payever_payment_id, 'pay-2', status)

    def test_orphan_of_other_reference_is_not_known(self):
        other = self._create_tx('S99999', payever_payment_id='pay-5')
        self._process('pay-1', 'STATUS_FAILED', tx=other)
        self.assertEqual(other.state, 'cancel')

    def test_orphan_acceptance_moves_draft_transaction(self):
        self._process('pay-1', 'STATUS_ACCEPTED')
        self.assertEqual(self.tx.state, 'authorized')
        self.assertEqual(self.tx.payever_payment_id, 'pay-1')

    # Confirmed transactions stay with their payment

    def test_authorized_transaction_ignores_any_other_payment(self):
        self.tx._set_authorized()
        for status in ('STATUS_FAILED', 'STATUS_DECLINED', 'STATUS_ACCEPTED', 'STATUS_PAID'):
            self._process('pay-7', status)
            self.assertEqual(self.tx.state, 'authorized', status)
            self.assertEqual(self.tx.payever_payment_id, 'pay-2', status)

    # The tied payment

    def test_own_payment_failure_still_cancels(self):
        self._process('pay-2', 'STATUS_FAILED')
        self.assertEqual(self.tx.state, 'cancel')

    def test_own_payment_acceptance_authorizes(self):
        self._process('pay-2', 'STATUS_ACCEPTED')
        self.assertEqual(self.tx.state, 'authorized')

    def test_own_payment_paid_after_authorized(self):
        self.tx._set_authorized()
        self._process('pay-2', 'STATUS_PAID')
        self.assertEqual(self.tx.state, 'done')

    # Payments payever creates in its own checkout

    def test_payment_created_in_payever_checkout_sets_pending(self):
        """With the generic method the payment may get another ID than at creation."""
        self._process('pay-9', 'STATUS_IN_PROCESS')
        self.assertEqual(self.tx.state, 'pending')
        self.assertEqual(self.tx.payever_payment_id, 'pay-9')
        self.assertEqual(self.tx.provider_reference, 'pay-9')

    def test_payment_created_in_payever_checkout_can_decline(self):
        self._process('pay-9', 'STATUS_DECLINED')
        self.assertEqual(self.tx.state, 'cancel')
        self.assertEqual(self.tx.payever_payment_id, 'pay-9')

    def test_payment_created_in_payever_checkout_can_be_accepted(self):
        self._process('pay-9', 'STATUS_ACCEPTED')
        self.assertEqual(self.tx.state, 'authorized')
        self.assertEqual(self.tx.payever_payment_id, 'pay-9')

    def test_transaction_without_payment_id_adopts_it(self):
        """Transactions created before this fix carry no payment ID yet."""
        tx = self._create_tx('S10974')
        self._process('pay-8', 'STATUS_ACCEPTED', tx=tx)
        self.assertEqual(tx.state, 'authorized')
        self.assertEqual(tx.payever_payment_id, 'pay-8')

    # Through the webhook / return URL handler

    def test_orphan_notification_through_controller(self):
        """The orphan's expiry webhook, read back from payever, changes nothing."""
        self.tx._set_authorized()
        orphan = self._payment_data(self.tx, 'pay-1', 'STATUS_FAILED')
        with self._patch_api(
            '_payever_retrieve_payment', return_value={'result': orphan}
        ) as retrieve:
            PayeverController._apply_verified_payment(self.tx, 'pay-1')
        retrieve.assert_called_once_with(self.provider, 'pay-1')
        self.assertEqual(self.tx.state, 'authorized')
        self.assertEqual(self.tx.payever_payment_id, 'pay-2')

    def test_own_notification_through_controller(self):
        own = self._payment_data(self.tx, 'pay-2', 'STATUS_PAID')
        with self._patch_api('_payever_retrieve_payment', return_value={'result': own}):
            PayeverController._apply_verified_payment(self.tx, 'pay-2')
        self.assertEqual(self.tx.state, 'done')


@tagged('post_install', '-at_install')
class TestPayeverIncident(PayeverCommon):
    """The incident end to end: checkout, rollback and replay, orphan expiry."""

    def test_replayed_checkout_then_late_expiry_keeps_order_paid(self):
        self.provider.payever_token_expires_at = fields.Datetime.now() - timedelta(minutes=1)
        with patch.object(
            provider_module.requests, 'post', return_value=_token_response()
        ), patch.object(
            provider_module.requests, 'request',
        ) as api_request:
            api_response = MagicMock(status_code=200)
            api_response.json.return_value = self._create_response('pay-1')
            api_request.return_value = api_response

            first = self._create_tx()
            first._get_specific_rendering_values({})
            first.unlink()  # The commit fails and Odoo rolls the request back.
            replay = self._create_tx()
            values = replay._get_specific_rendering_values({})

        api_request.assert_called_once()  # payever was asked for one payment only.
        self.assertEqual(values, {'api_url': 'https://checkout.example/pay-1'})
        self.assertEqual(replay.payever_payment_id, 'pay-1')

        # An hour later the payment is accepted; nothing else is left to expire.
        replay._payever_process_payment_data(
            self._payment_data(replay, 'pay-1', 'STATUS_ACCEPTED')
        )
        self.assertEqual(replay.state, 'authorized')
