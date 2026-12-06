export const SIMPLE_SUNO_PROMPT_MAX_CHARS = 500;
export const CUSTOM_SUNO_PROMPT_MAX_CHARS = 5000;

export function getSunoPromptLimit(customMode: boolean): number {
  return customMode ? CUSTOM_SUNO_PROMPT_MAX_CHARS : SIMPLE_SUNO_PROMPT_MAX_CHARS;
}

export function isSunoPromptWithinLimit(prompt: string, customMode: boolean): boolean {
  return String(prompt ?? "").trim().length <= getSunoPromptLimit(customMode);
}

export function getSunoBalanceQuote(
  availableCredits: number | null | undefined,
  requiredCredits: number | null | undefined,
): { available: number | null; required: number; missing: number; insufficient: boolean } {
  const available = typeof availableCredits === "number" && Number.isFinite(availableCredits)
    ? availableCredits
    : null;
  const required = typeof requiredCredits === "number" && Number.isFinite(requiredCredits)
    ? Math.max(0, requiredCredits)
    : 0;
  const missing = available === null ? 0 : Math.max(0, required - available);
  return { available, required, missing, insufficient: available !== null && missing > 0 };
}
