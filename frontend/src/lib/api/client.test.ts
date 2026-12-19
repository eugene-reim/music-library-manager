import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, getHealth, getMeta, requestJson } from "#lib/api/client";

function jsonResponse(payload: unknown, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("API client", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("fetches typed metadata from the versioned API path", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        api_version: "v1",
        api_prefix: "/api/v1",
        app_name: "Music Library Manager",
        environment: "test",
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const meta = await getMeta();

    expect(meta.api_version).toBe("v1");
    expect(meta.app_name).toBe("Music Library Manager");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/v1/meta");
    expect(init.credentials).toBe("same-origin");
    expect(new Headers(init.headers).get("Accept")).toBe("application/json");
  });

  it("sends JSON bodies and parses JSON responses", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);

    const result = await requestJson<{ ok: boolean }>("/echo", {
      method: "POST",
      body: JSON.stringify({ value: 1 }),
    });

    expect(result).toEqual({ ok: true });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
  });

  it("throws a typed ApiError without exposing response body text", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({ detail: "secret-token-should-not-leak" }, 503),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(getHealth()).rejects.toBeInstanceOf(ApiError);
    await getHealth().catch((error: unknown) => {
      expect(error).toBeInstanceOf(ApiError);
      const apiError = error as ApiError;
      expect(apiError.status).toBe(503);
      expect(apiError.message).toBe("API request failed with status 503");
      expect(apiError.message).not.toContain("secret-token-should-not-leak");
    });
  });

  it("handles non-JSON successful responses as protocol errors", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response("not-json", { status: 200, headers: { "Content-Type": "text/plain" } }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(getMeta()).rejects.toMatchObject({ name: "ApiError", status: 200 });
  });
});
