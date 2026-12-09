import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Sheet } from "@/components/ui/sheet";
import type { GenerationTask } from "@/lib/types";
import { safeExternalUrl } from "@/lib/utils";

type Requester = <T>(path: string, init?: RequestInit) => Promise<T>;
type Kind = "image" | "video" | "audio";
type Slot = { id: string; kind: Kind; title: string; required: boolean; replaceable: boolean };
type Prepared = {
  revision: number; owner_id: number; requires_confirmation: true;
  reader_assets?: Record<string, string>;
  trend: { title: string; preview_url?: string };
  recipe: { duration: number | null; resolution: string; aspect_ratio: string | null; slots: Slot[] };
};
type Quote = {
  cost_credits: number; billable_seconds: number; reference_seconds: number; can_run: boolean; confirmation: string;
};

const allowed: Record<Kind, string> = { image: ".jpg,.jpeg,.png,.webp", video: ".mp4,.mov,.webm", audio: ".wav,.mp3,.m4a,.aac,.flac,.ogg,.oga,.opus" };

export function HappyWanCuratedTrend({ id, restoreFrom, request, onClose, onTask }: {
  id: number; restoreFrom?: number; request: Requester; onClose: () => void; onTask: (task: GenerationTask) => void;
}) {
  const [form, setForm] = useState<Prepared | null>(null);
  const [assets, setAssets] = useState<Record<string, string>>({});
  const [quote, setQuote] = useState<Quote | null>(null);
  const [error, setError] = useState("");
  const [step, setStep] = useState<"opening" | "uploading" | "quote" | "run" | "idle">("opening");
  const [uncertain, setUncertain] = useState(false);
  const operation = useRef<AbortController | null>(null);
  const url = `/trends/${id}/happywan`;

  useEffect(() => {
    const controller = new AbortController();
    const query = restoreFrom ? `?from_generation=${restoreFrom}` : "";
    request<Prepared>(`${url}/prepare${query}`, { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted && value.requires_confirmation) {
        setForm(value);
        setAssets(value.reader_assets || {});
      }
    }).catch(caught => {
      if (!controller.signal.aborted) setError(caught instanceof Error ? caught.message : "Не удалось открыть рецепт.");
    }).finally(() => { if (!controller.signal.aborted) setStep("idle"); });
    return () => { controller.abort(); operation.current?.abort(); };
  }, [request, url, restoreFrom]);

  async function act(phase: "uploading" | "quote" | "run", callback: (signal: AbortSignal) => Promise<void>) {
    if (operation.current) return;
    const controller = new AbortController();
    operation.current = controller; setStep(phase); setError("");
    try { await callback(controller.signal); }
    catch (caught) {
      if (controller.signal.aborted) return;
      const status = (caught as { status?: number }).status;
      if (phase === "run" && (!status || status >= 500)) {
        setUncertain(true);
        setError("Не удалось получить подтверждение. Можно повторить отправку той же попытки: второго списания не будет.");
      } else {
        if (phase === "run") { setUncertain(false); setQuote(null); }
        setError(caught instanceof Error ? caught.message : "Не удалось выполнить действие.");
      }
    } finally { if (!controller.signal.aborted) { operation.current = null; setStep("idle"); } }
  }

  async function add(slot: Slot, file: File) {
    if (!form || uncertain) return;
    await act("uploading", async signal => {
      const data = new FormData();
      data.set("file", file);
      data.set("owner_id", String(form.owner_id));
      data.set("revision", String(form.revision));
      data.set("slot_id", slot.id);
      const asset = await request<{ asset_id: string; slot_id: string; kind: Kind }>(`${url}/assets`, { method: "POST", body: data, signal });
      if (asset.slot_id !== slot.id || asset.kind !== slot.kind || !asset.asset_id) throw new Error("Сервер не подтвердил файл.");
      if (!signal.aborted) { setQuote(null); setAssets(state => ({ ...state, [slot.id]: asset.asset_id })); }
    });
  }

  function checkout(run: boolean) {
    if (!form || (run && !quote?.can_run)) return;
    const body = { owner_id: form.owner_id, revision: form.revision, reader_assets: assets };
    if (!run) {
      return act("quote", async signal => {
        const value = await request<Quote>(`${url}/quote`, { method: "POST", body: JSON.stringify(body), signal });
        if (!value.confirmation || !Number.isFinite(value.cost_credits)) throw new Error("Сервер не подтвердил резерв.");
        if (!signal.aborted) setQuote(value);
      });
    }
    const confirmation = quote!.confirmation;
    return act("run", async signal => {
      const result = await request<{ task: GenerationTask }>(`${url}/run`, {
        method: "POST", body: JSON.stringify({ ...body, confirmation }), signal,
      });
      if (!result.task?.id) throw new Error("Не получили номер задачи.");
      if (!signal.aborted) { setQuote(null); setUncertain(false); onTask(result.task); }
    });
  }

  const preview = safeExternalUrl(form?.trend.preview_url || "");
  const missing = form?.recipe.slots.some(slot => slot.replaceable && slot.required && !assets[slot.id]);
  const busy = step !== "idle";
  return <Sheet open title={form?.trend.title || "Тренд HappyWan"}
    description="Проверьте материалы и подтвердите стоимость. При открытии ничего не запускается."
    onOpenChange={open => { if (!open && step !== "run") onClose(); }}>
    {step === "opening" ? <p role="status">Открываем рецепт…</p> : null}
    {form ? <div className="grid gap-3">
      {preview ? <video src={preview} controls muted playsInline preload="metadata" className="max-h-[42dvh] w-full rounded-lg" /> : null}
      <p className="text-sm">{form.recipe.resolution} · {form.recipe.duration ? `${form.recipe.duration} сек.` : "длительность исходного видео"}</p>
      {form.recipe.slots.map(slot => <div key={slot.id} className="grid gap-1 rounded-lg border p-3 text-sm">
        {slot.replaceable ? <label className="grid gap-1">{slot.title}{slot.required ? " · обязательно" : " · по желанию"}
          <input type="file" accept={allowed[slot.kind]} disabled={busy || uncertain}
            aria-label={`Загрузить: ${slot.title}`} onChange={event => {
              const file = event.target.files?.[0]; event.target.value = ""; if (file) void add(slot, file);
            }} />
        </label> : <strong>{slot.title} · сохранён в тренде</strong>}
        {assets[slot.id] ? <p>Материал добавлен</p> : null}
      </div>)}
      {quote ? <section aria-label="Подтверждение стоимости" className="grid gap-2 rounded-lg border p-3">
        <p>Резерв: <strong>{quote.cost_credits} кр.</strong> · {quote.billable_seconds} сек.</p>
        <p className="text-sm">Входное видео: {quote.reference_seconds} сек. Неиспользованный резерв вернётся.</p>
        {!quote.can_run ? <p>Не хватает кредитов.</p> : null}
        <Button type="button" disabled={busy || !quote.can_run} onClick={() => void checkout(true)}>
          {uncertain ? "Повторить отправку без второго списания" : "Подтвердить запуск"}
        </Button>
      </section> : <Button type="button" disabled={busy || missing} onClick={() => void checkout(false)}>Проверить цену</Button>}
    </div> : null}
    {error ? <p className="mt-2 text-sm text-destructive" role="alert">{error}</p> : null}
  </Sheet>;
}
