export const HAPPYWAN = "happywan";
export const happyWanResolutions = ["480p", "720p", "1080p"] as const;
export const happyWanRatios = ["adaptive", "1:1", "16:9", "9:16", "4:3", "3:4", "21:9"] as const;
export const happyWanSlots = { image_urls: 50, video_urls: 10, audio_urls: 10 } as const;

export type HappyWanSlot = keyof typeof happyWanSlots;
export type HappyWanScenario = "text" | "reference" | "edit";
export interface HappyWanOptions {
  scenario: HappyWanScenario;
  duration: number;
  resolution: typeof happyWanResolutions[number];
  aspect_ratio: typeof happyWanRatios[number];
  generate_audio: boolean;
  image_urls: string[];
  video_urls: string[];
  audio_urls: string[];
}

export function singleHappyWanPhoto(task: {
  gen_type: string; status: string; result_url?: string | null; result_urls?: string[];
}): string | undefined {
  if (task.gen_type !== "image" || !["done", "completed"].includes(task.status)) return;
  const urls = new Set([task.result_url, ...(task.result_urls || [])].filter(Boolean));
  if (urls.size === 1) return [...urls][0] || undefined;
}

export function defaultHappyWan(): HappyWanOptions {
  return {
    scenario: "text", duration: 5, resolution: "720p", aspect_ratio: "adaptive",
    generate_audio: true, image_urls: [], video_urls: [], audio_urls: [],
  };
}

export function decodeHappyWan(raw: unknown): HappyWanOptions | undefined {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return;
  const item = raw as HappyWanOptions;
  if (!["text", "reference", "edit"].includes(item.scenario)
    || !happyWanResolutions.includes(item.resolution) || !happyWanRatios.includes(item.aspect_ratio)
    || typeof item.generate_audio !== "boolean" || !Number.isInteger(item.duration)
    || item.duration < 2 || item.duration > 45) return;
  const draft = { ...defaultHappyWan(), scenario: item.scenario, duration: item.duration, resolution: item.resolution,
    aspect_ratio: item.aspect_ratio, generate_audio: item.generate_audio };
  for (const field of Object.keys(happyWanSlots) as HappyWanSlot[]) {
    const urls = item[field];
    if (!Array.isArray(urls) || urls.length > happyWanSlots[field]
      || urls.some(url => typeof url !== "string" || url.length > 2048 || !url.startsWith("https://"))) return;
    draft[field] = [...urls];
  }
  return draft;
}

export function happyWanBody(value?: HappyWanOptions): Record<string, unknown> {
  const options = decodeHappyWan(value) || defaultHappyWan();
  if (options.scenario === "text") {
    return { ...options, image_urls: [], video_urls: [], audio_urls: [] };
  }
  if (options.scenario === "edit") {
    const { duration: _duration, aspect_ratio: _ratio, ...edit } = options;
    return edit;
  }
  return options as unknown as Record<string, unknown>;
}
