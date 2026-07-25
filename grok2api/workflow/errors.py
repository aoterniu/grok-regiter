"""Workflow stable errors."""
from __future__ import annotations


class WorkflowError(Exception):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


class WorkflowDisabled(WorkflowError):
    def __init__(self):
        super().__init__("workflow_disabled", "FEATURE_WORKFLOW is disabled")


class WorkflowConflict(WorkflowError):
    def __init__(self, code: str = "conflict", message: str = "workflow conflict"):
        super().__init__(code, message)


class WorkflowNotFound(WorkflowError):
    def __init__(self):
        super().__init__("not_found", "job not found")


class WorkflowRetryable(WorkflowError):
    """Handler may raise this to force retry_wait without counting as permanent fail."""
    def __init__(self, code: str = "retryable", message: str = "retryable failure"):
        super().__init__(code, message)


class WorkflowValidationError(WorkflowError):
    """Raised when payload validation fails (unknown job_type, plaintext secret, etc.)."""
    def __init__(self, code: str = "validation_error", message: str = "workflow validation error"):
        super().__init__(code, message)


class WorkflowScopeError(WorkflowError):
    """Raised when a user tries to access a job outside their scope."""
    def __init__(self, code: str = "forbidden_scope", message: str = "job not found or access denied"):
        super().__init__(code, message)


class WorkflowCancelled(WorkflowError):
    def __init__(self):
        super().__init__("cancelled", "job cancelled")
