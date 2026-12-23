"""Safe manual (self-managed) monitoring-target registration runtime.

Pure catalog / validation / planning. Nothing in this package performs a kubectl, AWS or
database call at import time, and no runner is ever constructed by default: ``apply`` needs an
explicitly injected runner (see ``apply.apply_plan``). Deletion reuses the existing
``dbops_retirement`` primitives (marker, UID preconditions, shared lease) instead of inventing a
second destructive path, and never touches a source database.
"""
