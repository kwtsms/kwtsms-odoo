from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.kwtsms_sms.tools.sms_names import clean_name, clean_title


@tagged('post_install', '-at_install')
class TestSmsNames(TransactionCase):
    """Names typed by buyers must not carry links into an SMS."""

    def test_link_and_line_breaks_in_name(self):
        self.assertEqual(clean_name('Win a prize evil.com/x'), 'Win a prize evil com x')
        self.assertEqual(clean_name('Ali\r\nPay\tnow <b>'), 'Ali Pay now b')

    def test_hidden_links(self):
        for value in ('evil&#46;com', 'evil&amp;#46;com', 'evil&period;com', 'evil\u200b.com', 'evil\U0001f600.com', 'evil\u3002com'):
            self.assertEqual(clean_name(value), 'evil com')
            self.assertEqual(clean_title(value), 'evil com')
        # Empty placeholders are removed later, so they must not hold a link apart.
        self.assertEqual(clean_title('evil.{x}com'), 'evil. x com')
        self.assertEqual(clean_title('evil.#a#com'), 'evil. a#com')
        self.assertEqual(clean_name('evil.{x}com'), 'evil x com')
        for value in ('Water 1.5 L', 'H&M', 'Item #5'):
            self.assertEqual(clean_title(value), value)

    def test_long_arabic_name_cut_on_a_character(self):
        name = 'عبدالرحمن ' * 5
        self.assertEqual(clean_name(name), name[:30].strip())

    def test_normal_names_unchanged(self):
        for name in ('محمد العلي', "O'Brien", 'Al-Sabah', 'Abdul Rahman Al Mutairi'):
            self.assertEqual(clean_name(name), name)
        self.assertEqual(clean_name('Dr. Ali'), 'Dr Ali')

    def test_title(self):
        self.assertEqual(clean_title('Water 1.5 L'), 'Water 1.5 L')
        self.assertEqual(clean_title('see http://evil.com/x'), 'see http evil com x')
        self.assertEqual(len(clean_title('a' * 80)), 60)

    def test_templates_clean_names_and_keep_order_ids(self):
        template = self.env['kwtsms.sms.template'].create({
            'name': 'Names',
            'event_type': 'custom',
            'lang': 'en',
            'body': '{customer_name} {order_name} {lead_name}',
        })
        result = template.render_from_dict({
            'customer_name': 'evil.com/x',
            'order_name': 'INV/2026/00001',
            'lead_name': 'visit evil.com',
        })
        self.assertEqual(result, 'evil com x INV/2026/00001 visit evil com')
        partner = self.env['res.partner'].create({'name': 'evil.com/x'})
        order = self.env['sale.order'].create({'partner_id': partner.id})
        template.body = '{customer_name} {order_name}'
        self.assertEqual(template.render_template(order), 'evil com x %s' % order.name)
