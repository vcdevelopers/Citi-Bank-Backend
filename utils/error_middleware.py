import json
from .error_handler import format_standard_error


class StandardErrorResponseMiddleware:
    """
    Middleware that ensures any HTTP 4xx or 5xx JSON response adheres to the standard error envelope.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        # Only process error responses with JSON content
        if response.status_code >= 400:
            content_type = response.get('Content-Type', '')
            if 'application/json' in content_type:
                try:
                    # If response is a DRF Response that has not been rendered yet
                    if hasattr(response, 'data') and response.data is not None:
                        response.data = format_standard_error(response.data, response.status_code, request=request)
                        if hasattr(response, '_is_rendered') and response._is_rendered:
                            response.content = json.dumps(response.data).encode('utf-8')
                    else:
                        content = response.content.decode('utf-8')
                        data = json.loads(content)
                        formatted = format_standard_error(data, response.status_code, request=request)
                        response.content = json.dumps(formatted).encode('utf-8')
                except Exception:
                    # Pass through if parsing fails
                    pass

        return response
