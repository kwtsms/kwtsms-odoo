# Odoo 20 removed ir.config_parameter get_param/set_param; calls renamed to get_str/set_str
"""OTP verification controller for SMS-based 2FA and signup."""

import json
import logging
import secrets
import time
from datetime import datetime, timedelta

from odoo import http, fields, _
from odoo.exceptions import UserError
from odoo.http import request

from odoo.addons.kwtsms_sms.tools.otp_service import (
    generate_otp, verify_otp, generate_device_token, hash_user_agent,
    hash_device_token,
)

_logger = logging.getLogger(__name__)

# Session keys of the flows this module starts
_FLOW_KEYS = (
    'kwtsms_otp_passwordless_uid', 'kwtsms_otp_passwordless_from',
    'kwtsms_otp_passwordless_phone', 'kwtsms_otp_hold',
    'kwtsms_otp_reset_pending', 'kwtsms_otp_reset_phone', 'kwtsms_otp_reset_uid',
    'kwtsms_otp_signup_pending', 'kwtsms_otp_signup_phone', 'kwtsms_otp_signup_data',
)

# Codes asked for after the password step, and codes anyone can ask for with just a number,
# have their own cooldown and daily cap per phone
_SECOND_STEP_TYPES = ('portal_login', 'backend_login')
_ANONYMOUS_TYPES = ('passwordless', 'password_reset', 'signup')

# Phone flows that must answer the same whether or not the number has an account
_PHONE_FLOW_PREFIX = {
    'passwordless': 'kwtsms_otp_passwordless_',
    'password_reset': 'kwtsms_otp_reset_',
}


def _minutes_text(minutes, lang):
    """A number of minutes in words; the Arabic noun changes with the number."""
    if not (lang or '').startswith('ar'):
        return '1 minute' if minutes == 1 else '%d minutes' % minutes
    if minutes == 1:
        return 'دقيقة واحدة'
    if minutes == 2:
        return 'دقيقتين'
    return ('%d دقائق' if 3 <= minutes % 100 <= 10 else '%d دقيقة') % minutes


def _start_new_flow():
    """A new phone login, reset or signup drops whatever an earlier attempt left in the session."""
    for key in ('pre_uid', 'pre_login') + _FLOW_KEYS:
        request.session.pop(key, None)


class KwtSmsOtpController(http.Controller):
    """Handles OTP verification for SMS-based MFA."""

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_otp_config(self):
        """Read OTP configuration from system parameters."""
        ICP = request.env['ir.config_parameter'].sudo()
        return {
            'length': int(ICP.get_str('kwtsms.otp_length', '6')),
            'expiry_minutes': int(ICP.get_str('kwtsms.otp_expiry_minutes', '5')),
            'max_attempts': int(ICP.get_str('kwtsms.otp_max_attempts', '3')),
            'lockout_minutes': int(ICP.get_str('kwtsms.otp_lockout_minutes', '15')),
            'cooldown_seconds': int(ICP.get_str('kwtsms.otp_cooldown_seconds', '60')),
            'ip_daily_limit': int(ICP.get_str('kwtsms.otp_ip_daily_limit', '10')),
            'phone_daily_cap': int(ICP.get_str('kwtsms.otp_daily_phone_cap', '10')),
            'remember_days': int(ICP.get_str('kwtsms.otp_remember_days', '30')),
        }

    def _get_ip(self):
        """Get client IP address (Odoo proxy_mode sets remote_addr from the trusted proxy)."""
        # client IP from remote_addr (Odoo proxy_mode handles proxies)
        return request.httprequest.remote_addr or ''

    def _get_user_agent(self):
        """Get client User-Agent string."""
        return request.httprequest.headers.get('User-Agent', '')

    def _mask_phone(self, phone):
        """Mask phone number for display (show last 4 digits)."""
        if not phone or len(phone) < 4:
            return '****'
        return '****' + phone[-4:]

    def _log_otp(self, action, phone=None, user_id=None, otp_type=None,
                 error_reason=None):
        """Log an OTP event to the audit trail."""
        try:
            request.env['kwtsms.otp.log'].sudo().create({
                'phone': phone or '',
                'ip_address': self._get_ip(),
                'user_id': user_id,
                'otp_type': otp_type,
                'action': action,
                'error_reason': error_reason or '',
                'user_agent': self._get_user_agent(),
            })
        except Exception as e:
            _logger.error('kwtSMS OTP: Failed to log event: %s', e)

    def _resolve_phone(self, user):
        """Get normalized phone for a user, falling back to prepare_phone."""
        phone = user.partner_id.kwtsms_phone_normalized
        if not phone:
            raw = user.partner_id.phone or ''
            if raw:
                from odoo.addons.kwtsms_sms.tools.phone_utils import prepare_phone
                ICP = request.env['ir.config_parameter'].sudo()
                default_cc = ICP.get_str('kwtsms.default_country_code', '965')
                phone, _ = prepare_phone(raw, default_cc)
        return phone or ''

    def _determine_otp_type(self, user, passwordless=False):
        """Determine OTP type based on user and flow."""
        if passwordless:
            return 'passwordless'
        # Odoo 20 has_group() refuses other users; share = not internal
        if not user.share:
            return 'backend_login'
        return 'portal_login'

    def _phone_login_allowed(self, user):
        """Phone login without a password: portal users; internal users only when an admin allows it."""
        if user.share:
            return True
        ICP = request.env['ir.config_parameter'].sudo()
        return ICP.get_str('kwtsms.otp_passwordless_internal', 'False') == 'True'

    def _drop_refused_phone_login(self):
        """End a phone login whose user may no longer use it (checked again after the code was requested)."""
        session = request.session
        uid = session.get('kwtsms_otp_passwordless_uid')
        # pre_uid means the password step was done: that flow is not a phone login
        if not uid or session.get('pre_uid'):
            return False
        user = request.env['res.users'].sudo().browse(uid)
        if user.exists() and self._phone_login_allowed(user):
            return False
        session.pop('kwtsms_otp_passwordless_uid', None)
        session.pop('kwtsms_otp_passwordless_phone', None)
        return True

    def _take_lock(self, name, seconds=0):
        """Lock ``name`` until this request ends. False when another request keeps it."""
        deadline = time.monotonic() + seconds
        while True:
            request.env.cr.execute(
                'SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))',
                ('kwtsms_otp:' + name,),
            )
            if request.env.cr.fetchone()[0]:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _check_rate_limits(self, phone, otp_type, config):
        """Check rate limits. Returns error string or None if OK.

        Requests in the same moment pass one after the other: the locks are held until
        this request has saved its code. A request cannot see what another one saved after
        it began, so the limits are read again on a new cursor once the locks are taken.
        """
        ip = self._get_ip()
        Token = request.env['kwtsms.otp.token'].sudo()
        error = self._limit_error(Token, phone, otp_type, config, ip)
        if error:
            return error
        step = 'second' if otp_type in _SECOND_STEP_TYPES else 'first'
        if not self._take_lock('%s:%s' % (step, phone)) or not self._take_lock('ip:%s' % ip, 5):
            return _('Please wait before requesting another code.')
        with request.env.registry.cursor() as cr:
            return self._limit_error(
                Token.with_env(Token.env(cr=cr)), phone, otp_type, config, ip,
            )

    def _limit_error(self, Token, phone, otp_type, config, ip):
        """The limit this request breaks, as text, or None."""

        # Per-phone cooldown
        cooldown_cutoff = fields.Datetime.now() - timedelta(
            seconds=config['cooldown_seconds'],
        )
        # Any state counts, so a locked or expired token cannot be used to skip the wait
        bucket = _SECOND_STEP_TYPES if otp_type in _SECOND_STEP_TYPES else _ANONYMOUS_TYPES
        recent = Token.search([
            ('phone', '=', phone),
            ('otp_type', 'in', bucket),
            ('create_date', '>', cooldown_cutoff),
        ], limit=1)
        if recent:
            return _('Please wait before requesting another code.')

        # Per-phone daily cap (rolling 24 hours)
        phone_count = Token.search_count([
            ('phone', '=', phone),
            ('otp_type', 'in', bucket),
            ('create_date', '>', fields.Datetime.now() - timedelta(hours=24)),
        ])
        if phone_count >= config['phone_daily_cap']:
            return _('Too many requests. Try again tomorrow.')

        # Per-IP daily limit
        today_start = fields.Datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        ip_count = Token.search_count([
            ('ip_address', '=', ip),
            ('create_date', '>=', today_start),
        ])
        if ip_count >= config['ip_daily_limit']:
            return _('Too many requests. Try again tomorrow.')

        return None

    def _store_token(self, phone, otp_type, user_id, otp_hash, config, ip_address):
        """Replace the pending code of this phone and type with a new one."""
        Token = request.env['kwtsms.otp.token'].sudo()

        # Invalidate any existing pending tokens for this phone + type
        existing = Token.search([
            ('phone', '=', phone),
            ('otp_type', '=', otp_type),
            ('state', '=', 'pending'),
        ])
        if existing:
            existing.write({'state': 'expired'})

        Token.create({
            'phone': phone,
            'otp_hash': otp_hash,
            'otp_type': otp_type,
            'user_id': user_id,
            'ip_address': ip_address,
            'expires_at': fields.Datetime.now() + timedelta(
                minutes=config['expiry_minutes'],
            ),
        })

    def _create_and_send_otp(self, phone, otp_type, user_id, config):
        """Generate OTP, store token, send SMS. Returns error or None."""
        # Generate OTP
        plain_code, hashed_code = generate_otp(config['length'])
        self._store_token(phone, otp_type, user_id, hashed_code, config, self._get_ip())

        # Send SMS
        from odoo.addons.kwtsms_sms.tools.kwtsms_api import KwtSmsApi
        api = KwtSmsApi(request.env)
        company_name = request.env.company.name or ''
        message = '%s: Your verification code is %s. Valid for %d minutes.' % (
            company_name, plain_code, config['expiry_minutes'],
        )
        result = api.send(
            phone, message, recipient_type='otp',
        )
        if result.get('result') != 'OK':
            _logger.error(
                'kwtSMS OTP: SMS send failed: %s', result.get('description'),
            )
            return _('Could not send verification code. Please try again.')

        self._log_otp('request', phone=phone, user_id=user_id, otp_type=otp_type)
        return None

    def _phone_flow_user(self, otp_type, phone):
        """The one user who may get a code for this number, or None (the reason is logged)."""
        ICP = request.env['ir.config_parameter'].sudo()
        partners = request.env['res.partner'].sudo().search([
            ('kwtsms_phone_normalized', '=', phone),
        ])
        users = request.env['res.users'].sudo().search([
            ('partner_id', 'in', partners.ids),
            ('active', '=', True),
        ])
        if len(users) != 1:
            action = 'ambiguous_phone' if users else 'user_not_found'
            self._log_otp(action, phone=phone, otp_type=otp_type)
            return None

        if otp_type == 'passwordless':
            allowed = self._phone_login_allowed(users)
        else:
            # Internal users keep their own login and 2FA: no SMS reset unless allowed
            allowed = users.share or ICP.get_str(
                'kwtsms.otp_reset_internal', 'False',
            ) == 'True'
        if not allowed:
            self._log_otp(
                'user_not_found', phone=phone, user_id=users.id,
                otp_type=otp_type, error_reason='internal_user',
            )
            return None

        # A user with another two-step method (for example an authenticator app) must not
        # be able to skip it with an SMS code alone
        if otp_type == 'passwordless':
            mfa = users._mfa_type()
            if mfa and mfa != 'sms_otp':
                self._log_otp(
                    'request', phone=phone, user_id=users.id,
                    otp_type=otp_type, error_reason='other two-step method active',
                )
                return None
        return users

    def _request_phone_code(self, otp_type, phone, config, current=(None, None, None)):
        """Phone login and phone reset. Every outcome ends on the same code page.

        A refused request holds a code without a user, which nothing can match.
        ``current`` is (phone, uid, hold) of the flow the session already had.
        """
        uid = hold = None
        if self._check_rate_limits(phone, otp_type, config):
            self._log_otp(
                'request', phone=phone, otp_type=otp_type, error_reason='rate limited',
            )
            if current[0] == phone:
                # Asked twice: the code page stays on the code already requested
                uid, hold = current[1], current[2]
            else:
                # Kept apart from the number, so it neither counts for the limits
                # nor touches a code somebody else is waiting for
                hold = 'hold:' + secrets.token_hex(16)
                self._store_token(
                    hold, otp_type, None, generate_otp(config['length'])[1], config, False,
                )
        else:
            user = self._phone_flow_user(otp_type, phone)
            if not user:
                self._store_token(
                    phone, otp_type, None, generate_otp(config['length'])[1], config,
                    self._get_ip(),
                )
            elif self._create_and_send_otp(phone, otp_type, user.id, config):
                # Not delivered: the stored code becomes one that nothing can match
                request.env['kwtsms.otp.token'].sudo().search([
                    ('phone', '=', phone),
                    ('user_id', '=', user.id),
                    ('otp_type', '=', otp_type),
                    ('state', '=', 'pending'),
                ]).write({'user_id': False})
            else:
                uid = user.id

        session = request.session
        prefix = _PHONE_FLOW_PREFIX[otp_type]
        session[prefix + 'phone'] = phone
        for key, value in ((prefix + 'uid', uid), ('kwtsms_otp_hold', hold)):
            if value:
                session[key] = value
            else:
                session.pop(key, None)
        if otp_type == 'passwordless':
            session['kwtsms_otp_passwordless_from'] = session.get('uid')
        else:
            session['kwtsms_otp_reset_pending'] = True
        return request.redirect('/kwtsms/otp/verify')

    def _current_phone_flow(self, otp_type):
        """(phone, uid, hold) of the phone flow the session holds."""
        session = request.session
        prefix = _PHONE_FLOW_PREFIX[otp_type]
        return (
            session.get(prefix + 'phone'), session.get(prefix + 'uid'),
            session.get('kwtsms_otp_hold'),
        )

    def _check_device_trust(self, user_id, config):
        """Check if this device is trusted (remember-me cookie).

        Returns True if trusted and OTP should be skipped.
        """
        if config['remember_days'] <= 0:
            return False

        cookie = request.httprequest.cookies.get('kwtsms_otp_device')
        if not cookie:
            return False

        device_hash = hash_device_token(cookie)
        ua_hash = hash_user_agent(self._get_user_agent())

        Device = request.env['kwtsms.otp.device'].sudo()
        trust = Device.search([
            ('device_hash', '=', device_hash),
            ('user_id', '=', user_id),
            ('expires_at', '>', fields.Datetime.now()),
            ('user_agent_hash', '=', ua_hash),
        ], limit=1)

        if trust:
            self._log_otp('device_skip', user_id=user_id)
            return True
        return False

    def _render_otp_page(self, values):
        """Render the OTP verify template with defaults."""
        defaults = {
            'error': None,
            'message': None,
            'phone_masked': '',
            'can_resend': False,
            'cooldown_remaining': 0,
        }
        defaults.update(values)
        return request.render('kwtsms_sms.kwtsms_otp_verify_template', defaults)

    def _code_sent_page(self, phone, config):
        return self._render_otp_page({
            'message': _('Verification code sent.'),
            'phone_masked': self._mask_phone(phone),
            'cooldown_remaining': config['cooldown_seconds'],
        })

    def _drop_stale_flows(self):
        """Keep only the latest attempt held by the session."""
        session = request.session
        if session.get('pre_uid'):
            # Every flow of this module clears pre_uid when it starts, so a password step is newer
            for key in _FLOW_KEYS:
                session.pop(key, None)
        elif ((session.get('kwtsms_otp_passwordless_uid')
                or session.get('kwtsms_otp_passwordless_phone'))
                and session.get('kwtsms_otp_passwordless_from') != session.get('uid')):
            # Someone signed in with a password after this phone login was started
            for key in ('uid', 'phone'):
                session.pop('kwtsms_otp_passwordless_' + key, None)
            session.pop('kwtsms_otp_hold', None)

    def _refuse_other_second_step(self, uid, password_stage):
        """Return a redirect when this page is not the user's own second step, else None."""
        user = request.env['res.users'].sudo().browse(uid)
        mfa = user._mfa_type()
        if mfa == 'sms_otp' or (not mfa and not password_stage):
            return None
        if password_stage:
            return request.redirect(user._mfa_url() or '/web/login')
        request.session.pop('kwtsms_otp_passwordless_uid', None)
        request.session.pop('kwtsms_otp_passwordless_phone', None)
        return request.redirect('/web/login')

    def _finalize_login(self, uid, config, phone=None, otp_type=None):
        """Finalize session after successful OTP and set device cookie."""
        # Finalize session (Odoo native MFA completion)
        # finalize() pops pre_uid/pre_login and sets uid on session
        # Odoo 20 moved finalize() from the Session method to odoo.http.session.finalize(session, env)
        from odoo.http.session import finalize
        session = request.session
        pre_uid = session.get('pre_uid')
        uid = pre_uid or uid
        # The second step can change while the code page is open
        refused = self._refuse_other_second_step(uid, bool(pre_uid))
        if refused:
            return refused
        session.pop('kwtsms_otp_passwordless_uid', None)
        session.pop('kwtsms_otp_passwordless_from', None)
        session.pop('kwtsms_otp_passwordless_phone', None)
        if not pre_uid:
            # Phone login has no password step, so Odoo never set pre_uid/pre_login: set them
            # for the verified user, else finalize() fails with KeyError
            user = request.env['res.users'].sudo().browse(uid)
            session['pre_login'] = user.login
            session['pre_uid'] = user.id
        finalize(session, request.env)

        # Build redirect response
        response = request.redirect('/web')

        # Set device trust cookie if enabled
        if config['remember_days'] > 0:
            plain_token, hashed_token = generate_device_token()
            ua_hash = hash_user_agent(self._get_user_agent())
            request.env['kwtsms.otp.device'].sudo().create({
                'user_id': uid,
                'device_hash': hashed_token,
                'user_agent_hash': ua_hash,
                'expires_at': fields.Datetime.now() + timedelta(
                    days=config['remember_days'],
                ),
                'ip_address': self._get_ip(),
            })
            self._log_otp(
                'device_trusted', user_id=uid, otp_type=otp_type,
            )
            max_age = config['remember_days'] * 86400
            response.set_cookie(
                'kwtsms_otp_device', plain_token,
                max_age=max_age, httponly=True,
                secure=request.httprequest.scheme == 'https',
                samesite='Lax',
            )

        return response

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    @http.route('/kwtsms/otp/verify', type='http', auth='public',
                methods=['GET', 'POST'], sitemap=False, csrf=True)
    def otp_verify(self, **kwargs):
        """Handle OTP verification page (GET: show form, POST: verify)."""
        self._drop_stale_flows()

        # Check for signup flow (no user_id yet)
        signup_pending = request.session.get('kwtsms_otp_signup_pending')
        if signup_pending:
            return self._otp_verify_signup(kwargs)

        # Check for password reset flow
        reset_pending = request.session.get('kwtsms_otp_reset_pending')
        if reset_pending:
            return self._otp_verify_reset(kwargs)

        if self._drop_refused_phone_login():
            return request.redirect('/web/login?kwtsms_phone_sent=1')

        # Get pre_uid from session (set by Odoo MFA framework)
        pre_uid = request.session.get('pre_uid')
        passwordless_uid = request.session.get('kwtsms_otp_passwordless_uid')
        uid = pre_uid or passwordless_uid
        login_phone = None if pre_uid else request.session.get('kwtsms_otp_passwordless_phone')

        if not uid and not login_phone:
            return request.redirect('/web/login')

        config = self._get_otp_config()
        user, otp_type, phone = None, 'passwordless', login_phone
        if uid:
            user = request.env['res.users'].sudo().browse(uid)
            if not user.exists():
                return request.redirect('/web/login')

            refused = self._refuse_other_second_step(uid, bool(pre_uid))
            if refused:
                return refused
            otp_type = self._determine_otp_type(user, passwordless=not pre_uid)
            phone = login_phone or self._resolve_phone(user)

        if request.httprequest.method == 'GET':
            if otp_type == 'passwordless':
                # The code was requested by the form before this page: nothing to send
                return self._code_sent_page(phone, config)
            return self._handle_get(uid, user, phone, otp_type, config)

        # POST: verify submitted code
        return self._handle_post(uid, user, phone, otp_type, config, kwargs)

    def _otp_verify_signup(self, kwargs):
        """Handle OTP verify for signup flow (no user exists yet)."""
        phone = request.session.get('kwtsms_otp_signup_phone', '')
        if not phone:
            return request.redirect('/web/signup?kwtsms_error=invalid')

        config = self._get_otp_config()

        if request.httprequest.method == 'GET':
            return self._code_sent_page(phone, config)

        # POST: verify code
        otp_code = kwargs.get('otp_code', '').strip()
        if not otp_code:
            return self._render_otp_page({
                'error': _('Please enter the verification code.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        Token = request.env['kwtsms.otp.token'].sudo()
        token = Token.search([
            ('phone', '=', phone),
            ('otp_type', '=', 'signup'),
            ('state', '=', 'pending'),
        ], order='create_date desc', limit=1)

        if not token:
            return self._render_otp_page({
                'error': _('Code expired. Please request a new one.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        # Check expiry
        if token.expires_at and token.expires_at < fields.Datetime.now():
            token.write({'state': 'expired'})
            self._log_otp(
                'expired', phone=phone, otp_type='signup',
            )
            return self._render_otp_page({
                'error': _('Code expired. Please request a new one.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        # Check lockout
        if token.attempt_count >= config['max_attempts']:
            lockout_until = token.create_date + timedelta(
                minutes=config['lockout_minutes'],
            )
            if fields.Datetime.now() < lockout_until:
                token.write({'state': 'locked'})
                self._log_otp(
                    'locked_out', phone=phone, otp_type='signup',
                )
                return self._render_otp_page({
                    'error': _(
                        'Too many attempts. Try again in %s.'
                    ) % _minutes_text(config['lockout_minutes'], request.env.lang),
                    'phone_masked': self._mask_phone(phone),
                })
            else:
                token.write({'state': 'locked'})
                self._log_otp(
                    'expired', phone=phone, otp_type='signup',
                )
                return self._render_otp_page({
                    'error': _('Code expired. Please request a new one.'),
                    'phone_masked': self._mask_phone(phone),
                    'can_resend': True,
                })

        # Verify OTP
        if verify_otp(otp_code, token.otp_hash):
            token.write({'state': 'verified'})
            self._log_otp(
                'verify_ok', phone=phone, otp_type='signup',
            )

            # Store proof in session
            proof = json.dumps({
                'phone': phone,
                'verified_at': datetime.utcnow().isoformat(),
                'nonce': secrets.token_hex(16),
            })
            request.session['kwtsms_otp_verified_phone'] = proof

            # Clean up signup pending state
            request.session.pop('kwtsms_otp_signup_pending', None)
            request.session.pop('kwtsms_otp_signup_phone', None)

            # Redirect back to signup to complete form submission
            return request.redirect('/web/signup')

        # Wrong code
        token.write({'attempt_count': token.attempt_count + 1})
        remaining = config['max_attempts'] - token.attempt_count - 1
        self._log_otp(
            'verify_failed', phone=phone, otp_type='signup',
        )
        return self._render_otp_page({
            'error': _(
                'Invalid code. %d attempt(s) remaining.'
            ) % max(remaining, 0),
            'phone_masked': self._mask_phone(phone),
            'can_resend': True,
        })

    def _otp_verify_reset(self, kwargs):
        """Handle OTP verify for password reset flow."""
        phone = request.session.get('kwtsms_otp_reset_phone', '')
        uid = request.session.get('kwtsms_otp_reset_uid')
        if not phone:
            return request.redirect('/web/login')

        config = self._get_otp_config()

        if request.httprequest.method == 'GET':
            return self._code_sent_page(phone, config)

        # POST: verify code
        otp_code = kwargs.get('otp_code', '').strip()
        if not otp_code:
            return self._render_otp_page({
                'error': _('Please enter the verification code.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        Token = request.env['kwtsms.otp.token'].sudo()
        token = Token.search([
            ('phone', '=', request.session.get('kwtsms_otp_hold') or phone),
            ('user_id', '=', uid or False),
            ('otp_type', '=', 'password_reset'),
            ('state', '=', 'pending'),
        ], order='create_date desc', limit=1)

        if not token:
            return self._render_otp_page({
                'error': _('Code expired. Please request a new one.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        # Check expiry
        if token.expires_at and token.expires_at < fields.Datetime.now():
            token.write({'state': 'expired'})
            self._log_otp(
                'expired', phone=phone, user_id=uid,
                otp_type='password_reset',
            )
            return self._render_otp_page({
                'error': _('Code expired. Please request a new one.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        # Check lockout
        if token.attempt_count >= config['max_attempts']:
            lockout_until = token.create_date + timedelta(
                minutes=config['lockout_minutes'],
            )
            if fields.Datetime.now() < lockout_until:
                token.write({'state': 'locked'})
                self._log_otp(
                    'locked_out', phone=phone, user_id=uid,
                    otp_type='password_reset',
                )
                return self._render_otp_page({
                    'error': _(
                        'Too many attempts. Try again in %s.'
                    ) % _minutes_text(config['lockout_minutes'], request.env.lang),
                    'phone_masked': self._mask_phone(phone),
                })
            else:
                token.write({'state': 'locked'})
                self._log_otp(
                    'expired', phone=phone, user_id=uid,
                    otp_type='password_reset',
                )
                return self._render_otp_page({
                    'error': _('Code expired. Please request a new one.'),
                    'phone_masked': self._mask_phone(phone),
                    'can_resend': True,
                })

        # Verify OTP
        if verify_otp(otp_code, token.otp_hash) and uid:
            token.write({'state': 'verified'})
            self._log_otp(
                'verify_ok', phone=phone, user_id=uid,
                otp_type='password_reset',
            )

            # Store proof in session for password change
            proof = json.dumps({
                'user_id': uid,
                'verified_at': datetime.utcnow().isoformat(),
                'nonce': secrets.token_hex(16),
            })
            request.session['kwtsms_otp_reset_verified'] = proof

            # Clean up pending state
            request.session.pop('kwtsms_otp_reset_pending', None)
            request.session.pop('kwtsms_otp_reset_phone', None)

            # Redirect to password change form
            return request.redirect('/kwtsms/otp/new-password')

        # Wrong code
        token.write({'attempt_count': token.attempt_count + 1})
        remaining = config['max_attempts'] - token.attempt_count - 1
        self._log_otp(
            'verify_failed', phone=phone, user_id=uid,
            otp_type='password_reset',
        )
        return self._render_otp_page({
            'error': _(
                'Invalid code. %d attempt(s) remaining.'
            ) % max(remaining, 0),
            'phone_masked': self._mask_phone(phone),
            'can_resend': True,
        })

    def _handle_get(self, uid, user, phone, otp_type, config):
        """Handle GET request: check trust, send OTP, show form."""
        # Check device trust first. Never for phone login: there the code is the only
        # factor, so a remembered browser would log in with just a phone number.
        if otp_type != 'passwordless' and self._check_device_trust(uid, config):
            return self._finalize_login(uid, config)

        if not phone:
            self._log_otp(
                'invalid_phone', user_id=uid, otp_type=otp_type,
                error_reason='no phone on partner',
            )
            return self._render_otp_page({
                'error': _(
                    'No phone number on your account. '
                    'Contact your administrator.'
                ),
            })

        # Check rate limits
        rate_error = self._check_rate_limits(phone, otp_type, config)
        if rate_error:
            return self._render_otp_page({
                'error': rate_error,
                'phone_masked': self._mask_phone(phone),
                'cooldown_remaining': config['cooldown_seconds'],
            })

        # Generate and send OTP
        send_error = self._create_and_send_otp(phone, otp_type, uid, config)
        if send_error:
            return self._render_otp_page({
                'error': send_error,
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        return self._render_otp_page({
            'message': _('Verification code sent.'),
            'phone_masked': self._mask_phone(phone),
            'cooldown_remaining': config['cooldown_seconds'],
        })

    def _handle_post(self, uid, user, phone, otp_type, config, kwargs):
        """Handle POST request: verify OTP code."""
        otp_code = kwargs.get('otp_code', '').strip()
        if not otp_code:
            return self._render_otp_page({
                'error': _('Please enter the verification code.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        Token = request.env['kwtsms.otp.token'].sudo()
        token = Token.search([
            ('phone', '=', request.session.get('kwtsms_otp_hold') or phone),
            ('user_id', '=', uid or False),
            ('otp_type', '=', otp_type),
            ('state', '=', 'pending'),
        ], order='create_date desc', limit=1)

        if not token:
            return self._render_otp_page({
                'error': _('Code expired. Please request a new one.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        # Check expiry
        if token.expires_at and token.expires_at < fields.Datetime.now():
            token.write({'state': 'expired'})
            self._log_otp(
                'expired', phone=phone, user_id=uid, otp_type=otp_type,
            )
            return self._render_otp_page({
                'error': _('Code expired. Please request a new one.'),
                'phone_masked': self._mask_phone(phone),
                'can_resend': True,
            })

        # Check lockout
        if token.attempt_count >= config['max_attempts']:
            lockout_until = token.create_date + timedelta(
                minutes=config['lockout_minutes'],
            )
            if fields.Datetime.now() < lockout_until:
                token.write({'state': 'locked'})
                self._log_otp(
                    'locked_out', phone=phone, user_id=uid,
                    otp_type=otp_type,
                )
                return self._render_otp_page({
                    'error': _(
                        'Too many attempts. Try again in %s.'
                    ) % _minutes_text(config['lockout_minutes'], request.env.lang),
                    'phone_masked': self._mask_phone(phone),
                })
            else:
                # Lockout expired, token is permanently invalid
                token.write({'state': 'locked'})
                self._log_otp(
                    'expired', phone=phone, user_id=uid,
                    otp_type=otp_type,
                )
                return self._render_otp_page({
                    'error': _('Code expired. Please request a new one.'),
                    'phone_masked': self._mask_phone(phone),
                    'can_resend': True,
                })

        # Verify OTP
        if verify_otp(otp_code, token.otp_hash) and uid:
            token.write({'state': 'verified'})
            self._log_otp(
                'verify_ok', phone=phone, user_id=uid, otp_type=otp_type,
            )
            return self._finalize_login(
                uid, config, phone=phone, otp_type=otp_type,
            )

        # Wrong code
        token.write({'attempt_count': token.attempt_count + 1})
        remaining = config['max_attempts'] - token.attempt_count - 1
        self._log_otp(
            'verify_failed', phone=phone, user_id=uid, otp_type=otp_type,
        )
        return self._render_otp_page({
            'error': _(
                'Invalid code. %d attempt(s) remaining.'
            ) % max(remaining, 0),
            'phone_masked': self._mask_phone(phone),
            'can_resend': True,
        })

    @http.route('/kwtsms/otp/phone-login', type='http', auth='public',
                methods=['POST'], sitemap=False, csrf=True)
    def otp_phone_login(self, **kwargs):
        """Handle passwordless phone login: lookup user by phone, send OTP."""
        ICP = request.env['ir.config_parameter'].sudo()
        if ICP.get_str('kwtsms.otp_passwordless', 'False') != 'True':
            return request.redirect('/web/login')
        if ICP.get_str('kwtsms.enabled', 'False') != 'True':
            return request.redirect('/web/login')

        current = self._current_phone_flow('passwordless')
        _start_new_flow()

        phone_input = kwargs.get('phone', '').strip()
        country_code = kwargs.get('country_code', '').strip()
        if not country_code:
            country_code = ICP.get_str('kwtsms.default_country_code', '965')

        config = self._get_otp_config()

        # Validate phone format
        from odoo.addons.kwtsms_sms.tools.phone_utils import prepare_phone
        normalized, error = prepare_phone(phone_input, country_code)
        if error:
            # Clear format error - not enumeration risk
            return request.redirect('/web/login?kwtsms_phone_error=invalid')

        return self._request_phone_code('passwordless', normalized, config, current)

    @http.route('/kwtsms/otp/resend', type='http', auth='public',
                methods=['POST'], sitemap=False, csrf=True)
    def otp_resend(self, **kwargs):
        """Resend OTP code (invalidates previous, respects cooldown)."""
        self._drop_stale_flows()

        # Handle signup flow resend (no user exists yet)
        signup_pending = request.session.get('kwtsms_otp_signup_pending')
        if signup_pending:
            return self._otp_resend_signup()

        # Handle password reset flow resend
        reset_pending = request.session.get('kwtsms_otp_reset_pending')
        if reset_pending:
            return self._otp_resend_reset()

        if self._drop_refused_phone_login():
            return request.redirect('/web/login?kwtsms_phone_sent=1')

        pre_uid = request.session.get('pre_uid')
        passwordless_uid = request.session.get('kwtsms_otp_passwordless_uid')
        uid = pre_uid or passwordless_uid
        login_phone = None if pre_uid else request.session.get('kwtsms_otp_passwordless_phone')

        if not uid and not login_phone:
            return request.redirect('/web/login')

        config = self._get_otp_config()
        otp_type, phone = 'passwordless', login_phone
        if uid:
            user = request.env['res.users'].sudo().browse(uid)
            if not user.exists():
                return request.redirect('/web/login')

            refused = self._refuse_other_second_step(uid, bool(pre_uid))
            if refused:
                return refused
            otp_type = self._determine_otp_type(user, passwordless=not pre_uid)
            phone = login_phone or self._resolve_phone(user)

        if not phone:
            return request.redirect('/kwtsms/otp/verify')

        # Check rate limits
        rate_error = self._check_rate_limits(phone, otp_type, config)
        if rate_error:
            self._log_otp(
                'resend', phone=phone, user_id=uid, otp_type=otp_type,
                error_reason='cooldown',
            )
            return request.redirect('/kwtsms/otp/verify')

        # Generate and send new OTP (invalidates previous)
        if otp_type == 'passwordless':
            # Same checks as the first request, so a refused number stays indistinguishable
            self._request_phone_code(otp_type, phone, config)
        else:
            self._create_and_send_otp(phone, otp_type, uid, config)
        self._log_otp('resend', phone=phone, user_id=uid, otp_type=otp_type)
        return request.redirect('/kwtsms/otp/verify')

    def _otp_resend_signup(self):
        """Resend OTP for signup flow."""
        phone = request.session.get('kwtsms_otp_signup_phone', '')
        if not phone:
            return request.redirect('/web/signup')

        config = self._get_otp_config()

        # Check rate limits
        rate_error = self._check_rate_limits(phone, 'signup', config)
        if rate_error:
            self._log_otp(
                'resend', phone=phone, otp_type='signup',
                error_reason='cooldown',
            )
            return request.redirect('/kwtsms/otp/verify')

        # Generate and send new OTP (invalidates previous)
        self._create_and_send_otp(phone, 'signup', None, config)
        self._log_otp('resend', phone=phone, otp_type='signup')
        return request.redirect('/kwtsms/otp/verify')

    def _otp_resend_reset(self):
        """Resend OTP for password reset flow."""
        phone = request.session.get('kwtsms_otp_reset_phone', '')
        uid = request.session.get('kwtsms_otp_reset_uid')
        if not phone:
            return request.redirect('/web/login')

        config = self._get_otp_config()

        # Check rate limits
        rate_error = self._check_rate_limits(phone, 'password_reset', config)
        if rate_error:
            self._log_otp(
                'resend', phone=phone, user_id=uid,
                otp_type='password_reset', error_reason='cooldown',
            )
            return request.redirect('/kwtsms/otp/verify')

        # Generate and send new OTP (invalidates previous)
        self._request_phone_code('password_reset', phone, config)
        self._log_otp('resend', phone=phone, otp_type='password_reset')
        return request.redirect('/kwtsms/otp/verify')


class KwtSmsResetController(http.Controller):
    """Handle phone-based password reset via OTP."""

    @http.route('/kwtsms/otp/reset-password', type='http', auth='public',
                methods=['POST'], sitemap=False, csrf=True)
    def otp_reset_password(self, **kwargs):
        """Handle phone-based password reset: lookup user, send OTP."""
        ICP = request.env['ir.config_parameter'].sudo()
        if ICP.get_str('kwtsms.otp_password_reset', 'False') != 'True':
            return request.redirect('/web/login')
        if ICP.get_str('kwtsms.enabled', 'False') != 'True':
            return request.redirect('/web/login')

        otp_ctrl = KwtSmsOtpController()
        current = otp_ctrl._current_phone_flow('password_reset')
        _start_new_flow()

        phone_input = kwargs.get('phone', '').strip()
        country_code = kwargs.get('country_code', '').strip()
        if not country_code:
            country_code = ICP.get_str('kwtsms.default_country_code', '965')

        # Validate phone format
        from odoo.addons.kwtsms_sms.tools.phone_utils import prepare_phone
        normalized, error = prepare_phone(phone_input, country_code)
        if error:
            return request.redirect(
                '/web/login?kwtsms_reset_error=invalid_phone',
            )

        config = otp_ctrl._get_otp_config()
        return otp_ctrl._request_phone_code('password_reset', normalized, config, current)

    @http.route('/kwtsms/otp/new-password', type='http', auth='public',
                methods=['GET', 'POST'], sitemap=False, csrf=True)
    def otp_new_password(self, **kwargs):
        """Show and handle the new password form after OTP verification."""
        proof_raw = request.session.get('kwtsms_otp_reset_verified')
        if not proof_raw:
            return request.redirect('/web/login')

        # Validate proof freshness (10 minute window)
        try:
            proof = json.loads(proof_raw) if isinstance(
                proof_raw, str,
            ) else proof_raw
            verified_at = datetime.fromisoformat(proof.get('verified_at', ''))
            if (datetime.utcnow() - verified_at).total_seconds() > 600:
                request.session.pop('kwtsms_otp_reset_verified', None)
                return request.redirect('/web/login?kwtsms_reset_error=expired')
        except (json.JSONDecodeError, ValueError, TypeError):
            request.session.pop('kwtsms_otp_reset_verified', None)
            return request.redirect('/web/login')

        uid = proof.get('user_id')
        user = request.env['res.users'].sudo().browse(uid)
        if not user.exists():
            request.session.pop('kwtsms_otp_reset_verified', None)
            return request.redirect('/web/login')

        if request.httprequest.method == 'GET':
            return request.render(
                'kwtsms_sms.kwtsms_otp_new_password_template', {
                    'error': None,
                },
            )

        # POST: set new password
        password = kwargs.get('password', '')
        confirm_password = kwargs.get('confirm_password', '')

        if not password:
            return request.render(
                'kwtsms_sms.kwtsms_otp_new_password_template', {
                    'error': _('Please enter a new password.'),
                },
            )

        if len(password) < 8:
            return request.render(
                'kwtsms_sms.kwtsms_otp_new_password_template', {
                    'error': _('Password must be at least 8 characters.'),
                },
            )

        if password != confirm_password:
            return request.render(
                'kwtsms_sms.kwtsms_otp_new_password_template', {
                    'error': _('Passwords do not match.'),
                },
            )

        # Apply the Odoo password policy when auth_password_policy is installed
        if hasattr(user, '_check_password_policy'):
            try:
                user._check_password_policy([password])
            except UserError as e:
                return request.render(
                    'kwtsms_sms.kwtsms_otp_new_password_template', {
                        'error': str(e),
                    },
                )

        # Set the new password
        try:
            user.write({'password': password})
        except Exception as e:
            _logger.error('kwtSMS OTP: Password reset failed: %s', e)
            return request.render(
                'kwtsms_sms.kwtsms_otp_new_password_template', {
                    'error': _(
                        'Could not set password. Please try again.',
                    ),
                },
            )

        # Log success and clean up session
        otp_ctrl = KwtSmsOtpController()
        otp_ctrl._log_otp(
            'password_changed', user_id=uid,
            otp_type='password_reset',
        )
        request.session.pop('kwtsms_otp_reset_verified', None)
        request.session.pop('kwtsms_otp_reset_uid', None)

        return request.redirect('/web/login?kwtsms_reset_success=1')


class KwtSmsSignupController(http.Controller):
    """Override signup to add OTP phone verification before account creation.

    Inherits from AuthSignupHome via route override. When OTP signup is
    enabled, the POST flow is: collect phone -> send OTP -> verify -> store
    proof in session -> redirect back to signup -> super proceeds.
    """

    @http.route('/web/signup', type='http', auth='public', website=True,
                sitemap=False, csrf=True)
    def web_auth_signup(self, *args, **kwargs):
        """Intercept signup to require OTP phone verification."""
        from odoo.addons.auth_signup.controllers.main import AuthSignupHome
        _signup_home = AuthSignupHome()

        ICP = request.env['ir.config_parameter'].sudo()
        otp_enabled = (
            ICP.get_str('kwtsms.otp_signup', 'False') == 'True'
            and ICP.get_str('kwtsms.enabled', 'False') == 'True'
        )

        if not otp_enabled or request.httprequest.method == 'GET':
            # Back from a verified code: fill name and email again from what the visitor
            # typed (never the password), so only the password is left to enter
            if otp_enabled and request.session.get('kwtsms_otp_verified_phone'):
                data = request.session.get('kwtsms_otp_signup_data') or {}
                for key in ('login', 'name'):
                    if data.get(key) and not request.params.get(key):
                        request.params[key] = data[key]
            # OTP disabled or GET request: use standard signup
            return _signup_home.web_auth_signup(*args, **kwargs)

        from odoo.addons.kwtsms_sms.tools.phone_utils import prepare_phone
        default_cc = ICP.get_str('kwtsms.default_country_code', '965')
        phone = kwargs.get('phone', '').strip()

        # POST: check if phone is already verified via OTP proof. The proof lives only in
        # this server-side session and is single use: removed once the account exists, or
        # when it is expired, unreadable or used with another phone.
        verified = request.session.get('kwtsms_otp_verified_phone')
        if verified:
            # Validate proof freshness (10 minute window)
            try:
                proof = json.loads(verified) if isinstance(verified, str) else verified
                verified_at = datetime.fromisoformat(proof.get('verified_at', ''))
                if (datetime.utcnow() - verified_at).total_seconds() > 600:
                    # Proof expired
                    request.session.pop('kwtsms_otp_verified_phone', None)
                    return request.redirect('/web/signup?kwtsms_error=expired')
            except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                request.session.pop('kwtsms_otp_verified_phone', None)
                return request.redirect('/web/signup?kwtsms_error=invalid')

            # The account must use the phone that was verified (same normalizer as the send)
            normalized, error = prepare_phone(phone, default_cc)
            if error or not normalized or normalized != proof.get('phone'):
                request.session.pop('kwtsms_otp_verified_phone', None)
                request.session.pop('kwtsms_otp_signup_data', None)
                KwtSmsOtpController()._log_otp(
                    'verify_failed', phone=normalized or '', otp_type='signup',
                    error_reason='signup phone differs from the verified phone',
                )
                return request.redirect('/web/signup?kwtsms_error=phone_mismatch')

            # Proof valid: proceed with standard signup
            login = kwargs.get('login') or ''
            Users = request.env['res.users'].sudo().with_context(active_test=False)
            login_taken = not login or bool(Users.search_count([('login', '=', login)]))
            result = _signup_home.web_auth_signup(*args, **kwargs)
            # Keep the verified phone on the new account (never on an account that existed)
            if not login_taken:
                user = Users.search([('login', '=', login)], limit=1)
                if user:
                    # The account exists: the proof is used up. A failed submit keeps it.
                    request.session.pop('kwtsms_otp_verified_phone', None)
                    request.session.pop('kwtsms_otp_signup_data', None)
                    if not user.partner_id.phone:
                        user.partner_id.write({'phone': '+' + normalized})
            return result

        # No proof yet: extract phone from form, send OTP
        if not phone:
            return request.redirect('/web/signup?kwtsms_error=no_phone')

        normalized, error = prepare_phone(phone, default_cc)
        if error:
            return request.redirect('/web/signup?kwtsms_error=invalid_phone')

        otp_ctrl = KwtSmsOtpController()
        config = otp_ctrl._get_otp_config()

        # Check rate limits
        rate_error = otp_ctrl._check_rate_limits(normalized, 'signup', config)
        if rate_error:
            return request.redirect('/web/signup?kwtsms_error=rate_limit')

        _start_new_flow()

        # Store signup form data in session for after OTP verify
        # (never the password: the session is not a place for it)
        request.session['kwtsms_otp_signup_data'] = {
            k: v for k, v in kwargs.items() if 'password' not in k.lower()
        }
        request.session['kwtsms_otp_signup_phone'] = normalized

        # Generate and send OTP
        send_error = otp_ctrl._create_and_send_otp(
            normalized, 'signup', None, config,
        )
        if send_error:
            return request.redirect('/web/signup?kwtsms_error=send_failed')

        # Set session for OTP verify page
        request.session['kwtsms_otp_signup_pending'] = True
        return request.redirect('/kwtsms/otp/verify')
