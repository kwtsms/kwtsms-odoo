"""kwtSMS Message Template model."""

import logging
import re

from odoo import models, fields, api, _
from odoo.exceptions import UserError

from odoo.addons.kwtsms_sms.tools.phone_utils import count_sms_parts
from odoo.addons.kwtsms_sms.tools.sms_names import clean_name, clean_title

_logger = logging.getLogger(__name__)


class KwtSmsTemplate(models.Model):
    """Multilingual SMS templates with placeholders."""

    _name = 'kwtsms.sms.template'
    _description = 'kwtSMS Message Template'
    _order = 'event_type, lang, name'

    name = fields.Char(
        string='Name',
        required=True,
        translate=True,
    )
    event_type = fields.Selection([
        ('order_confirm', 'Order Confirmation'),
        ('order_cancel', 'Order Cancelled'),
        ('delivery_done', 'Delivery Completed'),
        ('invoice_posted', 'Invoice Posted'),
        ('payment_received', 'Payment Received'),
        ('admin_new_quotation', 'Admin: New Quotation'),
        ('admin_order_cancelled', 'Admin: Order Cancelled'),
        ('admin_large_order', 'Admin: Large Order Alert'),
        ('admin_low_stock', 'Admin: Low Stock Alert'),
        ('admin_incoming_shipment', 'Admin: Incoming Shipment'),
        ('admin_payment_received', 'Admin: Payment Received'),
        ('admin_invoice_overdue', 'Admin: Invoice Overdue'),
        ('admin_new_lead', 'Admin: New Lead Assigned'),
        ('admin_lead_stage_changed', 'Admin: Lead Stage Changed'),
        ('custom', 'Custom'),
    ], string='Event Type', required=True, default='custom')
    lang = fields.Selection([
        ('en', 'English'),
        ('ar', 'Arabic'),
    ], string='Language', required=True, default='en')
    body = fields.Text(
        string='Message Body',
        required=True,
        translate=True,
        help='Use placeholders: {order_name}, {customer_name}, {amount}, '
             '{company_name}, {picking_name}, {tracking_ref}, '
             '{invoice_name}, {payment_ref}, {amount_paid}, '
             '{salesperson}, {supplier_name}, {product_count}, {count}, '
             '{details}, {total_amount}, {lead_name}, {contact_name}, '
             '{old_stage}, {new_stage}',
    )
    active = fields.Boolean(
        string='Active',
        default=True,
    )
    model_id = fields.Many2one(
        'ir.model',
        string='Related Model',
    )
    company_id = fields.Many2one(
        'res.company',
        string='Company',
        default=lambda self: self.env.company,
    )
    is_system = fields.Boolean(
        string='System Template',
        default=False,
        help='System templates have locked name, event type, language, and model. Only the message body can be edited.',
    )
    char_count = fields.Integer(
        string='Characters',
        compute='_compute_sms_info',
        store=True,
    )
    page_count = fields.Integer(
        string='SMS Pages',
        compute='_compute_sms_info',
        store=True,
    )
    is_unicode = fields.Boolean(
        string='Unicode',
        compute='_compute_sms_info',
        store=True,
    )

    # Fields that are locked on system templates (only body and active can be changed)
    _LOCKED_FIELDS = {'name', 'event_type', 'lang', 'model_id', 'is_system'}

    def write(self, vals):
        """Prevent changing locked fields on system templates."""
        locked_changes = self._LOCKED_FIELDS & set(vals.keys())
        if locked_changes:
            for record in self:
                if record.is_system:
                    raise UserError(
                        _('Cannot change %s on system templates. '
                          'Only the message body can be edited.')
                        % ', '.join(sorted(locked_changes))
                    )
        return super().write(vals)

    def unlink(self):
        """Prevent deleting system templates."""
        for record in self:
            if record.is_system:
                raise UserError(
                    _('Cannot delete system template "%s". '
                      'You can archive it instead.') % record.name
                )
        return super().unlink()

    @api.depends('body')
    def _compute_sms_info(self):
        for record in self:
            if record.body:
                chars, pages, unicode_msg = count_sms_parts(record.body)
                record.char_count = chars
                record.page_count = pages
                record.is_unicode = unicode_msg
            else:
                record.char_count = 0
                record.page_count = 0
                record.is_unicode = False

    def render_template(self, record):
        """Render template by replacing placeholders with record values.

        Supports both {placeholder} and #placeholder# syntax.

        Args:
            record: Odoo recordset to get values from.

        Returns:
            str: Rendered message text.
        """
        self.ensure_one()
        if not self.body:
            return ''

        values = {}
        if hasattr(record, 'name'):
            values['order_name'] = record.name or ''
            values['picking_name'] = record.name or ''
            values['invoice_name'] = record.name or ''
            values['payment_ref'] = record.name or ''
        if hasattr(record, 'partner_id') and record.partner_id:
            values['customer_name'] = clean_name(record.partner_id.name)
        if hasattr(record, 'amount_total'):
            currency = record.currency_id.symbol if hasattr(record, 'currency_id') and record.currency_id else ''
            values['amount'] = '%s %s' % (record.amount_total, currency)
        if hasattr(record, 'amount') and not hasattr(record, 'amount_total'):
            currency = record.currency_id.symbol if hasattr(record, 'currency_id') and record.currency_id else ''
            values['amount_paid'] = '%s %s' % (record.amount, currency)
            values['amount'] = '%s %s' % (record.amount, currency)
        if hasattr(record, 'ref') and record.ref:
            values['payment_ref'] = record.ref
        if hasattr(record, 'company_id') and record.company_id:
            values['company_name'] = record.company_id.name or ''
        elif self.env.company:
            values['company_name'] = self.env.company.name or ''
        if hasattr(record, 'carrier_tracking_ref'):
            values['tracking_ref'] = record.carrier_tracking_ref or ''

        result = self.body
        for key, val in values.items():
            result = result.replace('#%s#' % key, str(val))
            result = result.replace('{%s}' % key, str(val))

        # Clean up fragments left by empty placeholders
        # Remove unreplaced placeholders (both syntaxes)
        result = re.sub(r'#\w+#', '', result)
        result = re.sub(r'\{\w+\}', '', result)
        # Remove label patterns like "Tracking: " when value was empty
        result = re.sub(r'\S+:\s*$', '', result, flags=re.MULTILINE)
        # Collapse multiple spaces
        result = re.sub(r'  +', ' ', result)
        return result.strip()

    def render_from_dict(self, context_data):
        """Render template by replacing placeholders from a dict.

        Used by admin notifications where values come from aggregated
        data (cron summaries) or explicitly built dicts rather than
        a single record's fields.

        Args:
            context_data: Dict mapping placeholder names to values.

        Returns:
            str: Rendered message text.
        """
        self.ensure_one()
        if not self.body:
            return ''

        # Buyers type these values; order numbers and the other keys stay as they are.
        cleaners = {
            'customer_name': clean_name,
            'contact_name': clean_name,
            'supplier_name': clean_name,
            'lead_name': clean_title,
        }

        result = self.body
        for key, val in context_data.items():
            if key in cleaners:
                val = cleaners[key](val)
            result = result.replace('{%s}' % key, str(val))

        # Clean up unreplaced placeholders
        result = re.sub(r'\{\w+\}', '', result)
        result = re.sub(r'  +', ' ', result)
        return result.strip()

    @api.model
    def get_template_for_event(self, event_type, lang='en'):
        """Find an active template for the given event type and language.

        Falls back to English if no template found for requested language.

        Args:
            event_type: Event type selection value.
            lang: Language code ('en' or 'ar').

        Returns:
            recordset: Template record, or empty recordset if not found.
        """
        template = self.search([
            ('event_type', '=', event_type),
            ('lang', '=', lang),
            ('active', '=', True),
        ], limit=1)

        if not template and lang != 'en':
            template = self.search([
                ('event_type', '=', event_type),
                ('lang', '=', 'en'),
                ('active', '=', True),
            ], limit=1)

        return template
