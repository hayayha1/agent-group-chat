from contextvars import ContextVar

# Context-local scope is inherited by to_thread, without mutating shared Builtins.
workspace_scope = ContextVar("workspace_scope", default=None)
bound_scope = ContextVar("bound_scope", default=False)
