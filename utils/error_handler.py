import uuid
import datetime
from django.utils import timezone
from rest_framework.views import exception_handler
from rest_framework.response import Response
from rest_framework import status


def _extract_error_details(data, prefix=''):
    """
    Recursively extract details array:
    [{"field": "email", "code": "INVALID_EMAIL", "message": "..."}]
    """
    details = []
    if isinstance(data, dict):
        for field, val in data.items():
            full_field = f"{prefix}.{field}" if prefix else str(field)
            if full_field in ('detail', 'error', 'message') and len(data) == 1:
                # Top level single message handled elsewhere
                continue
            if isinstance(val, list):
                for item in val:
                    msg = str(item)
                    code = "INVALID"
                    if hasattr(item, 'code'):
                        code = str(item.code).upper()
                    elif "unique" in msg.lower() or "already exists" in msg.lower() or "already in use" in msg.lower() or "duplicate" in msg.lower():
                        code = "ALREADY_EXISTS"
                    elif "required" in msg.lower() or "blank" in msg.lower():
                        code = "REQUIRED"
                    elif "email" in msg.lower():
                        code = "INVALID_EMAIL"
                    details.append({
                        "field": full_field,
                        "code": code,
                        "message": msg
                    })
            elif isinstance(val, dict):
                details.extend(_extract_error_details(val, prefix=full_field))
            else:
                msg = str(val)
                code = "REQUIRED" if "required" in msg.lower() else "INVALID"
                details.append({
                    "field": full_field,
                    "code": code,
                    "message": msg
                })
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, (dict, list)):
                details.extend(_extract_error_details(item, prefix=prefix))
            else:
                details.append({
                    "field": prefix or "non_field_errors",
                    "code": "INVALID",
                    "message": str(item)
                })
    return details


def get_request_debug_info(request):
    req_id = getattr(request, '_request_id', None)
    if not req_id:
        req_id = f"req_{uuid.uuid4().hex[:8]}"
        if request:
            try:
                request._request_id = req_id
            except Exception:
                pass

    tr_id = getattr(request, '_trace_id', None)
    if not tr_id:
        tr_id = f"trace_{uuid.uuid4().hex[:12]}"
        if request:
            try:
                request._trace_id = tr_id
            except Exception:
                pass

    return {
        "request_id": req_id,
        "timestamp": timezone.now().isoformat(),
        "path": getattr(request, 'path', '') if request else '',
        "method": getattr(request, 'method', '') if request else '',
        "trace_id": tr_id
    }


def format_standard_error(data, status_code, request=None):
    """
    Transforms any raw error payload into the user-specified standard:
    {
      "success": false,
      "error": {
        "code": "VALIDATION_ERROR",
        "message": "...",
        "details": [...]
      },
      "debug": {
        "request_id": "req_...",
        "timestamp": "...",
        "path": "...",
        "method": "...",
        "trace_id": "..."
      }
    }
    """
    # Check if already formatted
    if isinstance(data, dict) and data.get("success") is False and "error" in data and isinstance(data["error"], dict):
        return data

    # Default code & message by HTTP status code
    if status_code == 400:
        default_code = "VALIDATION_ERROR"
        default_message = "The submitted data is invalid."
    elif status_code == 401:
        default_code = "AUTHENTICATION_FAILED"
        default_message = "Authentication credentials were not provided or are invalid."
    elif status_code == 403:
        default_code = "PERMISSION_DENIED"
        default_message = "You do not have permission to perform this action."
    elif status_code == 404:
        default_code = "NOT_FOUND"
        default_message = "The requested resource was not found."
    elif status_code == 405:
        default_code = "METHOD_NOT_ALLOWED"
        default_message = "Method not allowed."
    elif status_code == 409:
        default_code = "CONFLICT"
        default_message = "A conflict occurred with the current state of the resource."
    elif status_code >= 500:
        default_code = "INTERNAL_SERVER_ERROR"
        default_message = "An unexpected server error occurred."
    else:
        default_code = "REQUEST_ERROR"
        default_message = "An error occurred while processing the request."

    message = default_message
    code = default_code
    details = []

    if isinstance(data, dict):
        # Extract explicit custom code or message
        if "error" in data:
            err_val = data["error"]
            if isinstance(err_val, str):
                message = err_val
            elif isinstance(err_val, dict):
                return {
                    "success": False,
                    "error": {
                        "code": err_val.get("code", default_code),
                        "message": err_val.get("message", default_message),
                        "details": err_val.get("details", [])
                    },
                    "debug": get_request_debug_info(request)
                }
        elif "detail" in data:
            message = str(data["detail"])
        elif "message" in data and isinstance(data["message"], str):
            message = data["message"]

        details = _extract_error_details(data)
        if message == default_message and len(details) == 1:
            message = details[0]["message"]
            if details[0].get("code") in ("ALREADY_EXISTS", "REQUIRED", "INVALID_EMAIL"):
                code = details[0]["code"]
    elif isinstance(data, list):
        details = _extract_error_details(data)
        if message == default_message and len(details) == 1:
            message = details[0]["message"]
            if details[0].get("code") in ("ALREADY_EXISTS", "REQUIRED", "INVALID_EMAIL"):
                code = details[0]["code"]
    elif isinstance(data, str):
        message = data

    return {
        "success": False,
        "error": {
            "code": code,
            "message": message,
            "details": details
        },
        "debug": get_request_debug_info(request)
    }


def custom_exception_handler(exc, context):
    """
    DRF Exception handler that wraps all exceptions in the standardized envelope.
    """
    response = exception_handler(exc, context)
    request = context.get('request')

    if response is not None:
        response.data = format_standard_error(response.data, response.status_code, request=request)
        return response

    # Unhandled 500 error
    debug_info = get_request_debug_info(request)
    return Response({
        "success": False,
        "error": {
            "code": "INTERNAL_SERVER_ERROR",
            "message": str(exc) or "An internal server error occurred.",
            "details": []
        },
        "debug": debug_info
    }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def api_error_response(message, code="VALIDATION_ERROR", details=None, status_code=status.HTTP_400_BAD_REQUEST, request=None, field=None):
    """
    Utility helper to generate a standardized error Response directly from views.
    """
    if details is None:
        details = []
        if field:
            details.append({
                "field": field,
                "code": code,
                "message": message
            })
    return Response({
        "success": False,
        "error": {
            "code": code,
            "message": message,
            "details": details
        },
        "debug": get_request_debug_info(request)
    }, status=status_code)
