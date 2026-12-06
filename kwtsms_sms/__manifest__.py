{
    'name': 'kwtSMS Gateway',
    'version': '19.0.4.0.2',  # 2026-11-18 02:05 +03: hotfix, login 403 + Missing Action + Arabic Sender ID term (was 19.0.4.0.1 load order fix), int-backport
    'summary': 'Send SMS via kwtSMS gateway with business event notifications',
    'description': """
kwtSMS Gateway for Odoo
=======================

Send SMS via Kuwait's leading SMS gateway directly from Odoo. Features:

* Direct kwtSMS API integration
* Auto-SMS on order confirmation, cancellation, delivery, invoice, and payment
* Multilingual templates (English + Arabic)
* Full SMS audit log with analytics
* Phone normalization for GCC numbers
* Bulk sending with automatic batching
* Dashboard with balance, stats, and quick actions
    """,
    'author': 'BoxLink',
    'website': 'https://www.kwtsms.com',
    'support': 'support@kwtsms.com',
    'category': 'Marketing/SMS Marketing',
    'license': 'OPL-1',
    'depends': [
        'base',
        'sms',
        'sale_management',
        'stock',
        'account',
        'crm',
        'mail',
        'auth_signup',
    ],
    'data': [
        'security/kwtsms_security.xml',
        'security/ir.model.access.csv',
        'data/kwtsms_data.xml',
        'data/ir_cron_data.xml',
        'views/kwtsms_sms_log_views.xml',
        'views/kwtsms_sms_template_views.xml',
        'views/kwtsms_settings_views.xml',
        'views/kwtsms_gateway_views.xml',
        'views/kwtsms_help_views.xml',
        # 2026-11-16 01:12 +03: wizard views load before the dashboard, whose button uses
        # %(kwtsms_sms.action_kwtsms_send_sms)d; the old order failed a fresh install. Task int-backport.
        'wizard/sms_compose_wizard_views.xml',
        'wizard/test_sms_wizard_views.xml',
        'views/kwtsms_dashboard_views.xml',
        'views/kwtsms_otp_templates.xml',
        'views/menu.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'kwtsms_sms/static/src/css/kwtsms_styles.css',
            'kwtsms_sms/static/src/js/test_sms_widget.js',
            'kwtsms_sms/static/src/xml/test_sms_widget.xml',
        ],
        # 2026-12-06 08:03 +03: dark token values, loaded only in dark mode (web.assets_web_dark), #2225
        'web.assets_web_dark': [
            'kwtsms_sms/static/src/css/kwtsms_dark.dark.scss',
        ],
    },
    'external_dependencies': {},
    'application': True,
    'installable': True,
    'auto_install': False,
    'post_init_hook': '_post_init_hook',
    'images': [
        'static/description/banner.png',
    ],
}
