# Changelog

All notable changes to the kwtSMS Gateway for Odoo module will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
with Odoo version prefix (e.g., 19.0.1.0.0).

## [0.4.3] - 2026-12-08

### Security
- Verification codes are no longer readable in the SMS log (masked; codes stored by older versions are masked on upgrade). The SMS log is now visible to kwtSMS Managers and administrators only.
- The per-IP limits on sign-up and login codes now use the real visitor address; a forged header can no longer bypass them.

### Fixed
- Arabic: every screen is now in Arabic (dashboard, gateway, help, settings, OTP pages); test mode reads "الإرسال التجريبي".
- Icons show on Odoo 20 (Odoo 20 replaced Font Awesome).
- Signing in to Odoo failed (error 403) once the module was installed on current Odoo releases; sign-in works again.
- After Login or Logout on the Gateway page, Odoo showed "Missing Action"; the page now reloads normally.
- The Send Test SMS box on the Gateway page failed to open on Odoo 20; it works now.
- Arabic: Sender ID now reads "اسم المرسل", the wording used in the kwtSMS account.
- Decimal credit values from the kwtSMS API are kept (balance, credits charged, SMS log); before, a balance of 0.5 read as 0 and stopped sending. Upgrade the module to update the columns.

### Added
- Odoo 20.0 branch (20.0.4.0.3), ported from 19.0. Fixes a fresh-install failure caused by the data file order.

### Changed
- The dashboard, gateway and help pages now follow Odoo's light and dark mode; the light look is unchanged.
- Phone examples show 965XXXXXXXX.
- Clearer help on test mode.

## [0.4.0] - 2026-03-17

### Added
- SMS OTP for portal and backend login, signup and password reset.
- Passwordless phone login.
- Remember this device.
- Odoo 19 two-factor login support.
- New Settings page.
- OTP SMS template in English and Arabic.
- CAPTCHA support.

## [0.3.0] - 2026-03-16

### Added
- Admin SMS alerts for Sales, Inventory, Accounting and CRM.
- Daily low stock and overdue invoice summaries.
- Admin templates in English and Arabic.

## [0.2.2] - 2026-03-13

### Added
- Order cancelled, invoice posted and payment received SMS.
- Dashboard and Help pages.
- Test SMS on the Gateway page.
- Full Arabic translation.

### Fixed
- Bug fixes.

## [0.2.1] - 2026-03-11

### Changed
- One send method for single and bulk SMS, duplicates removed.

## [0.2.0] - 2026-03-10

### Added
- Bulk SMS to many numbers at once.

### Fixed
- Bug fixes.

## [0.1.0] - 2026-03-09

### Added
- First release: kwtSMS gateway for Odoo with order and delivery SMS, English and Arabic templates, bulk sending, test
  mode, SMS log, dashboard and help page.
