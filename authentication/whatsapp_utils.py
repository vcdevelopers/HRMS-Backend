import json
import os
import urllib.parse
import urllib.request
import urllib.error


def normalize_phone_number(phone: str) -> str:
    """Normalize phone number to digits with country code (defaults to 91 for 10-digit numbers)."""
    if not phone:
        return ""
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    if len(digits) == 10:
        return f"91{digits}"
    return digits


def send_gupshup_whatsapp(phone_number: str, template_id: str, params: list[str]) -> tuple[bool, str | None]:
    """
    Send a WhatsApp template message via Gupshup API.
    Returns (success, error_message).
    """
    app_name = os.environ.get("GUPSHUP_APP_NAME", "BpcUAT")
    source_number = os.environ.get("GUPSHUP_SOURCE_NUMBER", "919136344868")
    api_key = os.environ.get("GUPSHUP_API_KEY", "3x1dxjsyvyh663ezbssnclffoydoxmmu")

    destination = normalize_phone_number(phone_number)
    if not destination:
        return False, "Phone number not found for this user."

    if not template_id:
        return False, "Gupshup template name/ID is not configured for this site."

    payload = urllib.parse.urlencode({
        "channel": "whatsapp",
        "source": source_number,
        "destination": destination,
        "src.name": app_name,
        "template": json.dumps({
            "id": str(template_id).strip(),
            "params": [str(p) for p in params],
        }),
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.gupshup.io/wa/api/v1/template/msg",
        data=payload,
        headers={
            "apikey": api_key,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                return True, None
            return False, f"Gupshup API returned status {resp.status}: {body}"
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return False, f"Gupshup HTTP {e.code}: {err_body}"
    except Exception as e:
        return False, f"Failed to send WhatsApp message: {str(e)}"
