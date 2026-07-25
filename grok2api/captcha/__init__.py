"""Captcha provider contracts and source-management helpers."""
from .source import OhMyCaptchaSourceResolver, ResolvedSource, SourceConfig, SourceResolutionError

# OhMyCaptchaProvider lives in captcha.ohmycaptcha and is deliberately not
# imported here: source-management tooling must work without HTTP dependencies.
__all__ = ["OhMyCaptchaSourceResolver", "ResolvedSource", "SourceConfig", "SourceResolutionError"]
