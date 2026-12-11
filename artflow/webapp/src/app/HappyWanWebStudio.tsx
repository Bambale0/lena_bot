import { HappyWanPermissions } from "@/features/happywan-permissions";
import { HappyWanCuratedTrend } from "@/features/happywan-curated-trend";
import { useEffect, useRef, useState } from "react";
import { HappyWanMaterials } from "@/components/happywan-materials";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { decodeHappyWan, defaultHappyWan, HAPPYWAN, happyWanBody } from "@/lib/happywan";
import { kling4Intent } from "@/lib/kling4";
import { safeExternalUrl } from "@/lib/utils";
import type { GenerationTask, ModelInfo, UserProfile } from "@/lib/types";

type Quote = {
  cost_credits: number; balance_credits: number; billable_seconds: number;
  output_seconds: number | null; reference_seconds: number; can_run: boolean;
};
type AccountState = "loading" | "signed-out" | "unavailable" | "ready";

async function cookieRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`/api/web${path}`, {
    ...init, credentials: "same-origin", cache: "no-store",
    headers: init.body instanceof FormData ? undefined : { "Content-Type": "application/json" },
  });
  const result = await response.json().catch(() => null);
  if (!response.ok) {
    const message = result?.error || result?.detail || "Сервис недоступен. Попробуйте позже.";
    throw Object.assign(new Error(typeof message === "string" ? message : "Проверьте параметры."), {
      status: response.status,
    });
  }
  return (result?.data ?? result) as T;
}

function positiveQueryId(parameter: string): number | undefined {
  const value = new URLSearchParams(location.search).get(parameter);
  return value && /^[1-9][0-9]{0,9}$/.test(value) ? Number(value) : undefined;
}

export function HappyWanWebStudio() {
  const manage = positiveQueryId("manage_feed");
  const feedId = positiveQueryId("feed_generation");
  const trendId = feedId ? -feedId : positiveQueryId("trend");
  const restoreFrom = positiveQueryId("from_generation");
  const [curatedOpen, setCuratedOpen] = useState(Boolean(trendId));
  const [account, setAccount] = useState<AccountState>("loading");
  const [user, setUser] = useState<UserProfile | null>(null);
  const [draft, setDraft] = useState(defaultHappyWan);
  const [prompt, setPrompt] = useState("");
  const [uploading, setUploading] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const [quote, setQuote] = useState<Quote | null>(null);
  const [task, setTask] = useState<GenerationTask | null>(null);
  const [notice, setNotice] = useState("");
  const action = useRef(false);

  useEffect(() => {
    const abort = new AbortController();
    async function init() {
      try {
        const profile = await cookieRequest<UserProfile>("/me", { signal: abort.signal });
        if (!profile || !Number.isSafeInteger(profile.id)) throw Object.assign(new Error("Войдите на сайте."), { status: 401 });
        const models = await cookieRequest<ModelInfo[]>("/models/video", { signal: abort.signal });
        if (abort.signal.aborted) return;
        setUser(profile);
        // An unpublished one-shot QA trend uses the same cookie identity but
        // does not need, or receive, a public catalogue flag. The server
        // still checks the exact permitted account and trend.
        setAccount(trendId || (Array.isArray(models) && models.some(model => model.key === HAPPYWAN)) ? "ready" : "unavailable");
        const repeat = new URLSearchParams(location.search).get("repeat");
        if (repeat && /^[1-9][0-9]{0,9}$/.test(repeat)) {
          const recipe = await cookieRequest<{ prompt: string; options: Record<string, unknown> }>(
            `/happywan/generations/${repeat}/recipe`, { signal: abort.signal },
          );
          if (abort.signal.aborted) return;
          const restored = decodeHappyWan({
            ...recipe.options, duration: recipe.options.duration ?? 5,
            aspect_ratio: recipe.options.aspect_ratio ?? "adaptive",
          });
          if (restored && typeof recipe.prompt === "string") {
            setDraft(restored); setPrompt(recipe.prompt);
          } else setNotice("Не удалось восстановить рецепт. Новый запуск не создан.");
        }
      } catch (error) {
        if (abort.signal.aborted) return;
        if ((error as {status?: number}).status === 401) {
          setUser(null); setAccount("signed-out");
        } else {
          setAccount(current => current === "ready" ? current : "unavailable");
          setNotice(error instanceof Error ? error.message : "Не удалось открыть студию.");
        }
      }
    }
    void init();
    return () => abort.abort();
  }, [trendId]);

  useEffect(() => {
    if (!task || !["pending", "processing", "queued"].includes(task.status)) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const result = await cookieRequest<GenerationTask>(`/generations/${task.id}`, { signal: abort.signal });
        if (!abort.signal.aborted && result.id === task.id) setTask(result);
      } catch {
        if (!abort.signal.aborted) setNotice("Не удалось обновить статус. Задание осталось в истории.");
      }
    };
    timer = setTimeout(() => void poll(), 4500);
    return () => { if (timer) clearTimeout(timer); abort.abort(); };
  }, [task]);

  async function upload(file: File, signal: AbortSignal) {
    if (!user) throw new Error("Сначала войдите на сайте.");
    const form = new FormData();
    form.append("file", file);
    form.append("owner_id", String(user.id));
    return cookieRequest<{ url: string; kind: string }>("/happywan/assets", { method: "POST", body: form, signal });
  }

  async function confirm(run: boolean) {
    if (!user || action.current || uploading || !prompt.trim()) return;
    action.current = true;
    setWaiting(true);
    setNotice("");
    const body = {
      model: HAPPYWAN, prompt: prompt.trim(), happywan: happyWanBody(draft), happywan_owner_id: user.id,
    };
    try {
      const current = await cookieRequest<Quote>("/generate/video/quote", {
        method: "POST", body: JSON.stringify(body),
      });
      if (!Number.isFinite(current.cost_credits) || current.cost_credits <= 0 ||
          typeof current.can_run !== "boolean") throw new Error("Стоимость не подтверждена.");
      if (!run || !current.can_run || quote?.cost_credits !== current.cost_credits ||
          quote?.billable_seconds !== current.billable_seconds) {
        if (run) setNotice("Цена изменилась. Подтвердите новый резерв.");
        setQuote(current);
        return;
      }
      const intent = await kling4Intent(body, user.id, 0);
      const gen = await cookieRequest<GenerationTask>("/generate/video", {
        method: "POST", body: JSON.stringify({ ...body, quoted_credits: current.cost_credits, intent_id: intent.id }),
      });
      intent.clear();
      setTask(gen); setQuote(null);
      setNotice(`Задача №${gen.id} принята.`);
    } catch (error) {
      if ((error as {status?: number}).status === 401) {
        setUser(null); setAccount("signed-out"); setDraft(defaultHappyWan()); setPrompt(""); setQuote(null);
      }
      setNotice(error instanceof Error ? error.message : "Не удалось подтвердить запуск.");
    } finally { action.current = false; setWaiting(false); }
  }

  const result = safeExternalUrl(task?.result_url || "");
  return <main className="mx-auto grid min-h-screen max-w-3xl content-start gap-4 px-4 py-6 text-foreground">
    <a className="text-sm text-primary" href="/#account">← В кабинет APIX</a>
    <header className="space-y-1">
      <h1 className="text-2xl font-bold">Студия HappyWan</h1>
      <p className="text-sm text-muted-foreground">Видео по тексту, референсам или исходному ролику.</p>
    </header>
    {account === "loading" ? <p role="status">Проверяю доступ…</p> : null}
    {account === "signed-out" ? <p>Войдите через <a className="text-primary underline" href="/#account">кабинет APIX</a>, затем откройте студию снова.</p> : null}
    {account === "unavailable" ? <p>HappyWan сейчас недоступен для этого аккаунта.</p> : null}
    {account === "ready" && user ? <>
      {manage ? <HappyWanPermissions id={manage} request={cookieRequest} /> : trendId ? <>
        {curatedOpen ? <HappyWanCuratedTrend id={trendId} restoreFrom={restoreFrom ?? task?.id}
          request={cookieRequest} onClose={() => setCuratedOpen(false)}
          onTask={generation => { setTask(generation); setCuratedOpen(false); }} /> :
          <Button type="button" onClick={() => setCuratedOpen(true)}>Открыть рецепт</Button>}
      </> : <>
      <label className="grid gap-1 text-sm">Промпт
        <Textarea className="min-h-24" value={prompt} maxLength={20_000} disabled={uploading || waiting}
          onChange={event => { setPrompt(event.target.value); setQuote(null); }} />
      </label>
      <HappyWanMaterials key={user.id} value={draft} prompt={prompt} busy={uploading || waiting}
        onBusyChange={setUploading} onUpload={upload} onChange={(next, updatedPrompt) => {
          setDraft(next); setQuote(null); if (updatedPrompt !== undefined) setPrompt(updatedPrompt);
        }} />
      {quote ? <section aria-label="Подтверждение стоимости" className="grid gap-2 rounded-lg border p-3 text-sm">
        <p>Максимальный резерв: <strong>{quote.cost_credits} кр.</strong> · {quote.billable_seconds} сек.</p>
        <p>Баланс: {quote.balance_credits} кр. Неиспользованный резерв вернётся.</p>
        <Button type="button" disabled={!quote.can_run || waiting || uploading} onClick={() => void confirm(true)}>Подтвердить запуск</Button>
      </section> : <Button type="button" disabled={waiting || uploading || !prompt.trim()} onClick={() => void confirm(false)}>Проверить цену</Button>}
      </>}
      {task ? <section aria-label="Результат HappyWan" className="grid gap-1 rounded-lg border p-3 text-sm">
        <p>Задача №{task.id} · {task.status === "done" ? "готова" : task.status === "failed" ? "не выполнена" : "обрабатывается"}</p>
        {result ? <a className="text-primary underline" href={result}>Открыть видео</a> : null}
      </section> : null}
    </> : null}
    {notice ? <p role="status" className="text-sm">{notice}</p> : null}
  </main>;
}
