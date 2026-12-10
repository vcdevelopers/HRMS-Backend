import json
import logging
import os
import re
import requests
from django.conf import settings

logger = logging.getLogger('hrms.whatsapp.gupshup')

# Default Gupshup Configuration from environment / settings (Zero hardcoded credentials)
DEFAULT_API_KEY = getattr(settings, 'GUPSHUP_API_KEY', '') or os.getenv('GUPSHUP_API_KEY', '')
DEFAULT_APP_NAME = getattr(settings, 'GUPSHUP_APP_NAME', '') or os.getenv('GUPSHUP_APP_NAME', '')
DEFAULT_SOURCE_PHONE = (
    getattr(settings, 'GUPSHUP_SOURCE_NUMBER', '')
    or os.getenv('GUPSHUP_SOURCE_NUMBER', '')
    or getattr(settings, 'GUPSHUP_SOURCE_PHONE', '')
    or os.getenv('GUPSHUP_SOURCE_PHONE', '')
)


class GupshupWhatsAppService:
    """
    Enterprise WhatsApp Dispatcher via Gupshup WhatsApp Business API.
    Enforces dynamic site-level isolation, permissions, and template configuration.
    """

    @staticmethod
    def clean_phone(phone: str) -> str:
        """Standardizes phone number into 91XXXXXXXXXX format."""
        if not phone:
            return ""
        digits = re.sub(r'\D', '', str(phone))
        if digits.startswith('0') and len(digits) == 11:
            digits = digits[1:]
        if len(digits) == 10:
            digits = '91' + digits
        return digits

    @classmethod
    def get_site_config(cls, employee=None, site=None) -> dict:
        """
        Resolves WhatsApp configuration strictly from the target Site.
        Returns None if WhatsApp is disabled for that site.
        """
        target_site = site
        if not target_site and employee:
            target_site = getattr(employee, 'site', None)

        if not target_site:
            return None

        # Condition 3: If toggle is disabled, WhatsApp feature is strictly locked
        if not getattr(target_site, 'whatsapp_enabled', False):
            logger.info(f"[WHATSAPP LOCKED] WhatsApp is disabled for Site: {target_site.name} (ID: {target_site.id})")
            return None

        api_key = target_site.whatsapp_api_key or DEFAULT_API_KEY
        app_name = target_site.whatsapp_app_name or DEFAULT_APP_NAME
        source_phone = target_site.whatsapp_source_phone or DEFAULT_SOURCE_PHONE

        return {
            'site_id': target_site.id,
            'site_name': target_site.name,
            'api_key': api_key,
            'app_name': app_name,
            'source_phone': cls.clean_phone(source_phone),
            'otp_template': target_site.whatsapp_otp_template or '',
            'login_id_template': (target_site.whatsapp_login_id_template or '').strip(),
            'welcome_template': (target_site.whatsapp_welcome_template or '').strip(),
        }

    @classmethod
    def dispatch_template(cls, config: dict, phone: str, template_name: str, params: list) -> dict:
        """Sends an approved WhatsApp Template Message via Gupshup."""
        destination = cls.clean_phone(phone)
        if not destination or len(destination) < 12:
            return {"success": False, "error": "Invalid phone number format."}

        api_key = config.get('api_key') or DEFAULT_API_KEY
        source = config.get('source_phone') or DEFAULT_SOURCE_PHONE
        app_name = config.get('app_name') or DEFAULT_APP_NAME

        url = "https://api.gupshup.io/wa/api/v1/template/msg"
        headers = {
            "apikey": api_key,
            "Content-Type": "application/x-www-form-urlencoded"
        }

        template_payload = {
            "id": template_name,
            "params": [str(p) for p in params]
        }

        payload = {
            "channel": "whatsapp",
            "source": source,
            "destination": destination,
            "template": json.dumps(template_payload),
            "src.name": app_name
        }

        masked = destination[:4] + '****' + destination[-4:]
        logger.info(f"[GUPSHUP WHATSAPP DISPATCH] App: {app_name} | Template: {template_name} | To: {masked} (Site: {config.get('site_name')})")

        try:
            resp = requests.post(url, data=payload, headers=headers, timeout=10)
            if resp.status_code in (200, 201, 202):
                logger.info(f"[GUPSHUP WHATSAPP SUCCESS] Sent template '{template_name}' to {masked}")
                return {
                    "success": True,
                    "response": resp.json() if resp.text.startswith('{') else resp.text,
                    "destination": masked
                }
            else:
                logger.error(f"[GUPSHUP WHATSAPP FAILED] HTTP {resp.status_code}: {resp.text}")
                return {
                    "success": False,
                    "status_code": resp.status_code,
                    "error": resp.text
                }
        except Exception as e:
            logger.error(f"[GUPSHUP WHATSAPP EXCEPTION] Failed to connect: {e}")
            return {"success": False, "error": str(e)}

    @classmethod
    def send_otp(cls, employee, phone: str, otp: str) -> dict:
        """Sends OTP via site-configured WhatsApp OTP template."""
        config = cls.get_site_config(employee=employee)
        if not config:
            return {"success": False, "locked": True, "error": "WhatsApp notifications disabled for this site."}

        template_name = config.get('otp_template') or 'hrms_otp'
        # Gupshup WhatsApp authentication template expects single parameter: the OTP string
        return cls.dispatch_template(config, phone, template_name, [otp])

    @classmethod
    def send_login_id(cls, employee, phone: str, login_id: str) -> dict:
        """Sends Login ID via site-configured WhatsApp template."""
        config = cls.get_site_config(employee=employee)
        if not config:
            return {"success": False, "locked": True, "error": "WhatsApp notifications disabled for this site."}

        template_name = config.get('login_id_template')
        if not template_name:
            # Condition 4: Gracefully handles when Login ID template is pending or blank
            logger.warning(f"[WHATSAPP LOGIN_ID] Template name not configured for Site '{config.get('site_name')}'.")
            return {
                "success": False,
                "pending": True,
                "error": "WhatsApp Login ID template is not yet configured for your site."
            }

        portal_url = getattr(settings, 'HRMS_PORTAL_URL', 'https://hrms.vibecopilot.ai')
        first_name = employee.first_name if employee else "Employee"
        return cls.dispatch_template(config, phone, template_name, [first_name, login_id, portal_url])
