"""Fixed-code failures of the Vertex route; no response body, key or prompt is carried."""
from __future__ import annotations


class VertexRouteError(RuntimeError):
    """Fixed-code failure; no response body, key or prompt is carried."""

    code = "gateway_unavailable"

    def __init__(self, message=None):
        super().__init__(message or self.code)
        self.code = message or self.code


class RouteConfigError(VertexRouteError):
    code = "gateway_unavailable"


class GatewayUnavailable(VertexRouteError):
    code = "gateway_unavailable"


class VertexBudgetExceeded(VertexRouteError):
    code = "vertex_budget"
