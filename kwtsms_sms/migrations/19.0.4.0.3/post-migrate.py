# 2026-12-08 14:52 +03: reload this module's Arabic texts with overwrite on upgrade to 19.0.4.0.3.
# Why: a plain module upgrade only adds missing translations, so screens translated by 19.0.4.0.2 kept the
# old wording (upgrade test: "وضع الاختبار" stayed instead of "الإرسال التجريبي"). Only kwtsms_sms terms change. #2258
# 2026-12-08 14:55 +03: SMS template name and body are put back exactly as they were after the reload, so texts a
# customer edited (in any language) are never replaced by the shipped ones. #2258
from psycopg2.extras import Json

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    # 2026-12-08 15:39 +03: Onyx #2280 item 1: mask verification codes already stored in old OTP log rows
    # (4+ digit runs, as the new _log_send does). #2258
    cr.execute(r"""UPDATE kwtsms_sms_log SET message_body = regexp_replace(message_body, '\d{4,}', '******', 'g')
                   WHERE recipient_type = 'otp' AND message_body ~ '\d{4,}'""")
    env = api.Environment(cr, SUPERUSER_ID, {})
    langs = env['res.lang'].search([('active', '=', True), ('code', '=like', 'ar%')]).mapped('code')
    if not langs:
        return
    cr.execute("SELECT id, name, body FROM kwtsms_sms_template")
    kept = cr.fetchall()
    env['ir.module.module']._load_module_terms(['kwtsms_sms'], langs, overwrite=True)
    for tid, name, body in kept:
        cr.execute("UPDATE kwtsms_sms_template SET name = %s, body = %s WHERE id = %s",
                   (Json(name) if name is not None else None, Json(body) if body is not None else None, tid))
    env['kwtsms.sms.template'].invalidate_model(['name', 'body'])
