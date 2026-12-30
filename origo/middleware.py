from django.middleware.gzip import GZipMiddleware


# Format som redan är komprimerade: kartplattor (webp, jpeg), geodatablocken
# (.json.gz som application/gzip) och liknande blir inte mindre, bara långsammare.
ALREADY_COMPRESSED = ("image/", "video/", "audio/", "font/woff2", "application/gzip", "application/zip")


class CompressionMiddleware(GZipMiddleware):
    """Gzip på alla svar utom de som redan är komprimerade och delsvar för
    ``Range``, vars byte måste stämma med filen. SVG är text och packas."""

    def process_response(self, request, response):
        content_type = response.get("Content-Type", "")
        compressed = content_type.startswith(ALREADY_COMPRESSED) and not content_type.startswith("image/svg")
        if compressed or response.status_code == 206:
            return response
        return super().process_response(request, response)
