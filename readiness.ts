/**
 * Public gateway readiness contract.
 *
 * Internal engine health contains deployment details and aggregate counters.
 * The public ingress only needs a boolean readiness result, never the raw
 * engine payload.
 */
export function isAnonymousHealthEndpoint(endpoint: string): boolean {
  return endpoint === "/health" || endpoint === "/readiness";
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function buildPublicReadinessResponse(engineResponse: unknown): {
  statusCode: 200 | 503;
  body: {
    status: "ready" | "not_ready";
    service: "SynapseMemory Unified Gateway";
    python_engine: "ready" | "unavailable";
  };
} {
  const ready = isRecord(engineResponse)
    && engineResponse.status === "READY"
    && engineResponse.error !== true;

  return {
    statusCode: ready ? 200 : 503,
    body: {
      status: ready ? "ready" : "not_ready",
      service: "SynapseMemory Unified Gateway",
      python_engine: ready ? "ready" : "unavailable",
    },
  };
}
