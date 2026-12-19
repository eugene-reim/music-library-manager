export interface HealthResponse {
  status: "ok" | "error";
  database: "ok" | "error";
  app_name: string;
  environment: string;
}

export interface MetaResponse {
  api_version: string;
  api_prefix: string;
  app_name: string;
  environment: string;
}

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message = `API request failed with status ${status}`,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const API_BASE = "/api/v1";

export async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (!headers.has("Accept")) {
    headers.set("Accept", "application/json");
  }
  if (init.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch(`${API_BASE}${path}`, {
    credentials: "same-origin",
    ...init,
    headers,
  });
  if (!response.ok) {
    throw new ApiError(response.status);
  }
  try {
    return (await response.json()) as T;
  } catch {
    throw new ApiError(response.status, `API returned invalid JSON for status ${response.status}`);
  }
}

export function getHealth(): Promise<HealthResponse> {
  return requestJson<HealthResponse>("/health");
}

export function getMeta(): Promise<MetaResponse> {
  return requestJson<MetaResponse>("/meta");
}
