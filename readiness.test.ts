import assert from "node:assert/strict";
import test from "node:test";

import {
  buildPublicReadinessResponse,
  isAnonymousHealthEndpoint,
} from "./readiness.ts";

test("public readiness strips aggregate and deployment details", () => {
  const internalEngineHealth = {
    status: "READY",
    storage_backend: "pgvector",
    row_level_security: "ENFORCED",
    embedding_provider: "private-provider",
    total_indexed_memories: 987654,
  };

  const result = buildPublicReadinessResponse(internalEngineHealth);

  assert.deepEqual(result, {
    statusCode: 200,
    body: {
      status: "ready",
      service: "SynapseMemory Unified Gateway",
      python_engine: "ready",
    },
  });
  assert.equal(JSON.stringify(result).includes("987654"), false);
  assert.equal(JSON.stringify(result).includes("pgvector"), false);
  assert.equal(JSON.stringify(result).includes("ENFORCED"), false);
});

test("public readiness reports unavailable without reflecting engine errors", () => {
  const result = buildPublicReadinessResponse({
    status: "UNHEALTHY",
    error: true,
    detail: "sensitive upstream database diagnostic",
    total_indexed_memories: 987654,
  });

  assert.deepEqual(result, {
    statusCode: 503,
    body: {
      status: "not_ready",
      service: "SynapseMemory Unified Gateway",
      python_engine: "unavailable",
    },
  });
  assert.equal(JSON.stringify(result).includes("sensitive"), false);
  assert.equal(JSON.stringify(result).includes("987654"), false);
});

test("only the exact engine health endpoints permit anonymous gateway probes", () => {
  assert.equal(isAnonymousHealthEndpoint("/health"), true);
  assert.equal(isAnonymousHealthEndpoint("/readiness"), true);
  assert.equal(isAnonymousHealthEndpoint("/api/readiness"), false);
  assert.equal(isAnonymousHealthEndpoint("/api/memories/list"), false);
});
