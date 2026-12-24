# Compute the stored phone of every contact again: some local numbers were saved empty or wrong.
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    partners = env['res.partner'].with_context(active_test=False).search([('phone', '!=', False)])
    env.add_to_compute(partners._fields['kwtsms_phone_normalized'], partners)
    partners.flush_recordset(['kwtsms_phone_normalized'])
