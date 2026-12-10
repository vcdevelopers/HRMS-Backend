import logging
import uuid
from django.utils import timezone
from rest_framework.views import exception_handler
from rest_framework.response import Response
from rest_framework import status
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError as DRFValidationError

logger = logging.getLogger('hrms.api')

STATUS_CODE_MAP = {
    400: "VALIDATION_ERROR",
    401: "UNAUTHORIZED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    429: "RATE_LIMIT_EXCEEDED",
    500: "INTERNAL_SERVER_ERROR",
}


def _build_debug_info(context):
    request = context.get('request') if context else None
    req_id = getattr(request, 'request_id', None) if request else None
    trace_id = getattr(request, 'trace_id', None) if request else None
    return {
        "request_id": req_id or f"req_{uuid.uuid4().hex[:8]}",
        "timestamp": timezone.now().isoformat(),
        "path": getattr(request, 'path', '') if request else '',
        "method": getattr(request, 'method', '') if request else '',
        "trace_id": trace_id or f"trace_{uuid.uuid4().hex[:12]}",
    }


def _extract_details(data):
    details = []
    if isinstance(data, dict):
        for field, value in data.items():
            if field == 'detail':
                continue
            if isinstance(value, list):
                for item in value:
                    code = getattr(item, 'code', None)
                    details.append({
                        "field": str(field),
                        "code": str(code).upper() if code else "INVALID",
                        "message": str(item),
                    })
            elif isinstance(value, dict):
                nested = _extract_details(value)
                for n in nested:
                    details.append({
                        "field": f"{field}.{n['field']}" if n['field'] else str(field),
                        "code": n['code'],
                        "message": n['message'],
                    })
            else:
                code = getattr(value, 'code', None)
                details.append({
                    "field": str(field),
                    "code": str(code).upper() if code else "INVALID",
                    "message": str(value),
                })
    elif isinstance(data, list):
        for item in data:
            code = getattr(item, 'code', None)
            details.append({
                "field": "non_field_errors",
                "code": str(code).upper() if code else "INVALID",
                "message": str(item),
            })
    return details


def custom_exception_handler(exc, context):
    """
    Standardizes error responses across all HRMS endpoints.
    Ensures that internal stack traces, database schema details, and
    file paths are never leaked to clients, while preserving descriptive
    validation messages for frontend forms.
    """
    if isinstance(exc, DjangoValidationError):
        if hasattr(exc, 'message_dict'):
            exc = DRFValidationError(detail=exc.message_dict)
        elif hasattr(exc, 'messages'):
            exc = DRFValidationError(detail=exc.messages)
        else:
            exc = DRFValidationError(detail=str(exc))

    response = exception_handler(exc, context)
    debug_info = _build_debug_info(context)

    if response is not None:
        default_code = getattr(exc, 'default_code', None)
        error_code = STATUS_CODE_MAP.get(
            response.status_code,
            str(default_code).upper() if default_code else "API_ERROR",
        )

        details = _extract_details(response.data)
        if isinstance(response.data, dict) and 'detail' in response.data:
            message = str(response.data['detail'])
        elif details:
            message = details[0]['message']
        elif isinstance(response.data, list) and response.data:
            message = str(response.data[0])
        else:
            message = "Validation failed." if response.status_code == 400 else "Request failed."

        response.data = {
            "success": False,
            "error": {
                "code": error_code,
                "message": message,
                "details": details,
            },
            "debug": debug_info,
        }
        return response

    view_name = context.get('view').__class__.__name__ if context.get('view') else 'UnknownView'
    logger.exception(f"Unhandled API exception in {view_name}: {str(exc)}")

    return Response(
        {
            "success": False,
            "error": {
                "code": "INTERNAL_SERVER_ERROR",
                "message": "An unexpected server error occurred. Please contact system administration.",
                "details": [],
            },
            "debug": debug_info,
        },
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )

