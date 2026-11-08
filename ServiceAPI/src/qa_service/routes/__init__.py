"""Route package: every handler validates input, then delegates to a service.

Scaffold-mode placeholders raise ``FeatureNotImplemented`` (501), while missing
runtime wiring maps to 503. No handler contains business rules.
"""
