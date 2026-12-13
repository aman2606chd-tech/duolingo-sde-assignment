import { errorFromResponse } from "@/lib/api-error";
import type { HealthResponse } from "@/types/health";
import { isRecord } from "@/lib/json";

function learnerHeaders(): Record<string, string> {
  if (typeof window === "undefined") return {};
  let id = localStorage.getItem("duo-guest-id");
  if (!id) { id = crypto.randomUUID(); localStorage.setItem("duo-guest-id", id); }
  return { "X-Learner-ID": id };
}

function playFeedback(correct: boolean) {
  if (typeof window === "undefined") return;
  try {
    const ctx = new AudioContext();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.connect(gain); gain.connect(ctx.destination);
    osc.frequency.setValueAtTime(correct ? 660 : 220, ctx.currentTime);
    osc.frequency.setValueAtTime(correct ? 880 : 165, ctx.currentTime + 0.12);
    gain.gain.setValueAtTime(0.08, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.28);
    osc.onended = () => { void ctx.close(); };
    osc.start(); osc.stop(ctx.currentTime + 0.3);
  } catch { /* Audio is optional. */ }
}

const DEFAULT_API_BASE_URL = "http://localhost:8000";

/**
 * Resolve the public API origin from `NEXT_PUBLIC_API_BASE_URL`.
 * Falls back to the local FastAPI port used during Stage 1 development.
 */
export function getApiBaseUrl(): string {
  const configuredUrl = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();
  return configuredUrl && configuredUrl.length > 0 ? configuredUrl : DEFAULT_API_BASE_URL;
}

/**
 * Perform a JSON GET against the FastAPI origin and return the parsed body.
 *
 * @throws ApiClientError when the network request fails or the status is not OK.
 */
export async function apiGet(path: string): Promise<unknown> {
  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    method: "GET",
    headers: { ...learnerHeaders(), Accept: "application/json", "X-Learner-Timezone": Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC" },
    cache: "no-store",
  });

  if (!response.ok) {
    throw await errorFromResponse(response);
  }

  return response.json();
}

/**
 * Perform a JSON POST against the FastAPI origin and return the parsed body.
 *
 * @throws ApiClientError when the network request fails or the status is not OK.
 */
export async function apiPost(path: string, body?: unknown): Promise<unknown> {
  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    method: "POST",
    headers: {
      ...learnerHeaders(),
      Accept: "application/json",
      "X-Learner-Timezone": Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
      "Content-Type": "application/json",
    },
    cache: "no-store",
    body: body === undefined ? undefined : JSON.stringify(body),
  });

  if (!response.ok) {
    throw await errorFromResponse(response);
  }

  const result: unknown = await response.json();
  if (isRecord(result) && typeof result.is_correct === "boolean") playFeedback(result.is_correct);
  return result;
}

/**
 * Perform a JSON PATCH against the FastAPI origin and return the parsed body.
 *
 * @throws ApiClientError when the network request fails or the status is not OK.
 */
export async function apiPatch(path: string, body: unknown): Promise<unknown> {
  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    method: "PATCH",
    headers: {
      ...learnerHeaders(),
      Accept: "application/json",
      "X-Learner-Timezone": Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
      "Content-Type": "application/json",
    },
    cache: "no-store",
    body: JSON.stringify(body),
  });

  if (!response.ok) {
    throw await errorFromResponse(response);
  }

  return response.json();
}

/**
 * Fetch backend readiness from `GET /health`.
 *
 * @returns Parsed health payload when the API responds with JSON.
 * @throws Error when the network request fails or the status is not OK.
 */
export async function fetchHealth(): Promise<HealthResponse> {
  const payload = await apiGet("/health");
  if (!isHealthResponse(payload)) {
    throw new Error("Health check returned an unexpected payload.");
  }
  return payload;
}

/**
 * Narrow an unknown JSON body to the health response contract.
 */
function isHealthResponse(payload: unknown): payload is HealthResponse {
  if (!isRecord(payload)) {
    return false;
  }
  return typeof payload.status === "string" && typeof payload.database === "string";
}
