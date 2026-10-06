"""Python SDK for the SCOPIO microscope gateway; see scopio_client/README.md."""

from .client import Scopio
from .errors import ScopioError

__all__ = ["Scopio", "ScopioError"]
