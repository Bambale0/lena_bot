import { useEffect, useRef, useState } from "react";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import {
  happyWanRatios, happyWanResolutions, happyWanSlots,
  type HappyWanOptions, type HappyWanSlot,
} from "@/lib/happywan";

type Props = {
  value: HappyWanOptions;
  prompt: string;
  busy: boolean;
  onBusyChange: (value: boolean) => void;
  onChange: (value: HappyWanOptions, prompt?: string) => void;
  onUpload: (file: File, signal: AbortSignal) => Promise<{ url: string; kind: string }>;
};

const slotData = {
  image_urls: ["Фото", "Image", "image/png,image/jpeg,image/webp", "image"],
  video_urls: ["Видео", "Video", "video/mp4,video/webm,video/quicktime", "video"],
  audio_urls: ["Аудио", "Audio", "audio/*", "audio"],
} as const;

export function HappyWanMaterials({value, prompt, busy, onBusyChange, onChange, onUpload}: Props) {
  const transfer = useRef<AbortController | null>(null);
  const [notice, setNotice] = useState("");
  // Keep the text being edited separate from the last duration valid for quoting.
  const [durationDraft, setDurationDraft] = useState<string | null>(null);
  useEffect(() => () => {
    transfer.current?.abort();
    onBusyChange(false);
  }, [onBusyChange]);

  async function upload(slot: HappyWanSlot, files: File[]) {
    if (!files.length || transfer.current) return;
    if (files.length + value[slot].length > happyWanSlots[slot]) {
      setNotice(`Лимит: ${happyWanSlots[slot]}. Выберите меньше файлов.`);
      return;
    }
    const controller = new AbortController();
    transfer.current = controller;
    setNotice("");
    onBusyChange(true);
    let next = value;
    try {
      for (let index = 0; index < files.length; index += 1) {
        setNotice(`Загружаю ${index + 1} из ${files.length}`);
        const timer = window.setTimeout(() => controller.abort("upload_timeout"), 120_000);
        try {
          const asset = await onUpload(files[index], controller.signal);
          if (controller.signal.aborted) return;
          if (asset.kind !== slotData[slot][3] || !asset.url.startsWith("https://")) {
            throw new Error("Сервер не подтвердил нужный тип файла.");
          }
          next = { ...next, [slot]: [...next[slot], asset.url] };
          onChange(next);
        } finally { window.clearTimeout(timer); }
      }
      setNotice("");
    } catch (error) {
      setNotice(controller.signal.aborted
        ? "Загрузка прервана. Уже загруженные файлы сохранены."
        : (error instanceof Error ? error.message : "Материал не загрузился."));
    } finally {
      transfer.current = null;
      onBusyChange(false);
    }
  }

  function remove(slot: HappyWanSlot, index: number) {
    const token = slotData[slot][1];
    const pattern = new RegExp(`(?<![\\p{L}\\p{N}_@])(@${token} ?|${token})([0-9]+)(?![\\p{L}\\p{N}_])`, "gu");
    const refs = [...prompt.matchAll(pattern)];
    if (refs.some(match => Number(match[2]) === index + 1)) {
      setNotice(`Сначала уберите @${token} ${index + 1} из промпта.`);
      return;
    }
    const adjusted = prompt.replace(pattern, (match, prefix, digits) =>
      Number(digits) > index + 1 ? `${prefix}${Number(digits) - 1}` : match);
    onChange({ ...value, [slot]: value[slot].filter((_, item) => item !== index) }, adjusted);
    setNotice("");
  }

  return <section aria-label="Студия HappyWan" className="grid gap-3 rounded-xl border border-border p-3">
    <fieldset disabled={busy} className="grid min-w-0 gap-3">
      <label className="grid gap-1 text-xs">Режим HappyWan
        <Select value={value.scenario} onChange={(event) => onChange({
          ...value, scenario: event.target.value as HappyWanOptions["scenario"],
        })}>
          <option value="text">Быстро · по описанию</option>
          <option value="reference">PRO · с референсами</option>
          <option value="edit">PRO · редактирование видео</option>
        </Select>
      </label>
      <label className="grid gap-1 text-xs">Разрешение
        <Select value={value.resolution} onChange={event => onChange({
          ...value, resolution: event.target.value as HappyWanOptions["resolution"],
        })}>{happyWanResolutions.map(item => <option key={item}>{item}</option>)}</Select>
      </label>
      {value.scenario !== "edit" ? <div className="grid grid-cols-2 gap-2">
        <label className="grid gap-1 text-xs">Длительность, сек
          <Input type="number" inputMode="numeric" min={2} max={45}
            value={durationDraft ?? value.duration}
            onBlur={() => setDurationDraft(null)}
            onChange={event => {
              const raw = event.currentTarget.value;
              setDurationDraft(raw);
              const seconds = Number(raw);
              if (Number.isInteger(seconds) && seconds >= 2 && seconds <= 45) {
                onChange({ ...value, duration: seconds });
              }
            }}/>
        </label>
        <label className="grid gap-1 text-xs">Формат
          <Select value={value.aspect_ratio} onChange={event => onChange({
            ...value, aspect_ratio: event.target.value as HappyWanOptions["aspect_ratio"],
          })}>{happyWanRatios.map(item => <option key={item} value={item}>{item === "adaptive" ? "Авто" : item}</option>)}</Select>
        </label>
      </div> : <p className="text-xs text-muted-foreground">Формат и длительность результата задаёт первое видео.</p>}
      <label className="flex items-center gap-2 text-xs">
        <input type="checkbox" checked={value.generate_audio} onChange={event =>
          onChange({ ...value, generate_audio: event.target.checked })}/> Видео со звуком
      </label>
      {value.scenario !== "text" ? (Object.keys(slotData) as HappyWanSlot[]).map(slot => {
        const [label, token, accept] = slotData[slot];
        return <div key={slot} className="grid gap-1 rounded-lg border border-border p-2 text-xs">
          <label className="grid gap-1">{label} · {value[slot].length}/{happyWanSlots[slot]}
            <input aria-label={`Загрузить ${label.toLowerCase()} HappyWan`} type="file" accept={accept} multiple
              onChange={event => {
                const files = Array.from(event.target.files || []);
                event.currentTarget.value = "";
                void upload(slot, files);
              }}/>
          </label>
          {value[slot].map((url, index) => <div key={`${url}:${index}`} className="flex justify-between gap-2">
            <code>@{token} {index + 1}</code>
            <button type="button" onClick={() => remove(slot, index)}>Убрать</button>
          </div>)}
        </div>;
      }) : null}
    </fieldset>
    {busy ? <button className="text-left text-xs" type="button" onClick={() => transfer.current?.abort()}>Отменить загрузку</button> : null}
    {notice ? <p aria-live="polite" className="text-xs">{notice}</p> : null}
    <p className="text-xs text-muted-foreground">В цену входят секунды результата и входных видео. Фото и аудио не добавляют тарифицируемых секунд.</p>
  </section>;
}
