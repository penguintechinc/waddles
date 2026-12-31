/** Narrows an unknown value to a plain string-keyed record. */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

/** Returns the first non-empty string among the candidates, or undefined. */
function firstString(...candidates: unknown[]): string | undefined {
  for (const candidate of candidates) {
    if (typeof candidate === 'string' && candidate.trim() !== '') return candidate;
  }
  return undefined;
}

/** Returns true when an Axios-shaped error represents an HTTP 404 response. */
export function isNotFoundError(error: unknown): boolean {
  if (!isRecord(error)) return false;
  const response = error['response'];
  return isRecord(response) && response['status'] === 404;
}

/**
 * Extracts a user-presentable message from anything a query/mutation can throw.
 * Handles Axios errors carrying hub-api's `{ error }` / `{ error: { message } }` / `{ message }` body, plain
 * `Error`s and strings; never returns raw objects or stack traces.
 */
export function getErrorMessage(error: unknown, fallback = 'Something went wrong. Please try again.'): string {
  if (typeof error === 'string') return firstString(error) ?? fallback;
  if (!isRecord(error)) return fallback;

  const response = error['response'];
  if (isRecord(response)) {
    const data = response['data'];
    if (isRecord(data)) {
      // hub-api's `error_response()` envelope nests the text: `{ success: false, error: { code, message } }`.
      const envelope = data['error'];
      const nested = isRecord(envelope) ? envelope['message'] : undefined;
      const fromBody = firstString(data['error'], nested, data['message'], data['detail']);
      if (fromBody) return fromBody;
    }
    if (response['status'] === 403) return 'You do not have permission to do that.';
    if (response['status'] === 404) return 'We could not find what you were looking for.';
  }
  return firstString(error['message']) ?? fallback;
}
