import { useEffect, useRef, useState, type ReactNode } from "react";
import { WinterSceneDecor } from "./winter-decor";

const HERO = import.meta.env.BASE_URL + "winter/hero.mp4";
const POSTER = import.meta.env.BASE_URL + "winter/hero.webp";

// The approved scene is an independent media layer; all controls remain real DOM.
export function WinterHero({ reduced, english, children }: { reduced: boolean; english: boolean; children: ReactNode }) {
  const host = useRef<HTMLElement>(null);
  const video = useRef<HTMLVideoElement>(null);
  const [visible, setVisible] = useState(true);
  const [failed, setFailed] = useState(false);
  const [ready, setReady] = useState(false);
  const [posterFailed, setPosterFailed] = useState(false);
  useEffect(() => {
    if (!host.current || !("IntersectionObserver" in window)) return;
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting), { threshold: .01 });
    observer.observe(host.current);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    const media = video.current;
    if (!media) return;
    const sync = () => {
      if (visible && !document.hidden && !reduced) {
        void media.play().catch(() => undefined);
      } else media.pause();
    };
    sync();
    document.addEventListener("visibilitychange", sync);
    media.addEventListener("canplay", sync);
    return () => {
      document.removeEventListener("visibilitychange", sync);
      media.removeEventListener("canplay", sync);
      media.pause();
    };
  }, [visible, reduced, failed]);
  return <article ref={host} className="winter-hero" data-testid="winter-hero">
    <div className="winter-hero-art" aria-hidden="true">
      {!posterFailed && <img className="winter-hero-ambient" src={POSTER} alt="" />}
      {!posterFailed && <img className="winter-hero-poster" src={POSTER} alt="" onError={() => setPosterFailed(true)} />}
      {!reduced && !failed && <video ref={video} className="winter-hero-video" data-winter-hero-video
        data-ready={ready} src={HERO} muted loop playsInline preload="auto" disablePictureInPicture
        onLoadedData={() => setReady(true)} onError={() => { setReady(false); setFailed(true); }} />}
    </div>
    <div className="winter-hero-shade" aria-hidden="true" />
    <WinterSceneDecor />
    <header className="winter-hero-copy">
      <h1>{english ? "Happy New Year!" : "С Новым годом!"}</h1>
      <p>{english ? "Create magic with APIX" : "Создавай магию вместе с APIX"}</p>
    </header>
    <div className="winter-hero-actions">{children}</div>
  </article>;
}
