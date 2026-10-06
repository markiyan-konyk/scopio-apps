class ScopioError(Exception):
    """Any failure talking to the SCOPIO gateway."""

    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status      # HTTP status code, when applicable
        self.payload = payload    # decoded error body / envelope, when available
