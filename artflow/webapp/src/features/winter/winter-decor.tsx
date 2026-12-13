import { useEffect, useRef, useId, type RefObject } from "react";
import { winterFrames, WINTER_DURATION, type WinterTrack } from "./winter-motion";
import "./winter-decor.css";

const tracks = new Set<WinterTrack>(["snow", "sway", "twinkle", "orbit", "frost"]);
function useWinterMotion(ref: RefObject<HTMLSpanElement | null>) {
  useEffect(() => {
    const root = ref.current;
    if (!root || typeof Element.prototype.animate !== "function") return;
    const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
    let visible = true;
    let animations: Animation[] = [];
    function sync() {
      if (preference.matches) {
        animations.forEach(a => a.cancel());
        animations = [];
        return;
      }
      if (!animations.length && root) {
        animations = Array.from(root.querySelectorAll<HTMLElement | SVGElement>("[data-winter-motion]")).flatMap(node => {
          const track = node.dataset.winterMotion as WinterTrack;
          if (!tracks.has(track)) return [];
          return [node.animate(winterFrames(track, Number(node.dataset.phase || 0)), {
            duration: WINTER_DURATION, iterations: Infinity, easing: "linear"
          })];
        });
      }
      animations.forEach(a => document.hidden || !visible ? a.pause() : a.play());
    }
    const observer = typeof IntersectionObserver === "function" ? new IntersectionObserver(entries => {
      visible = entries[0]?.isIntersecting ?? true;
      sync();
    }) : null;
    observer?.observe(root);
    preference.addEventListener("change", sync);
    document.addEventListener("visibilitychange", sync);
    sync();
    return () => {
      observer?.disconnect();
      preference.removeEventListener("change", sync);
      document.removeEventListener("visibilitychange", sync);
      animations.forEach(a => a.cancel());
    };
  }, [ref]);
}

function Snowflake({ x, y, size }: {x: number; y: number; size: number}) {
  return <g transform={`translate(${x} ${y}) scale(${size})`} stroke="currentColor" strokeWidth="1.25" fill="none" strokeLinecap="round">
    {Array.from({length: 6}, (_, i) => <g key={i} transform={`rotate(${i * 60})`}>
      <path d="M0 0V-12 M0 -5L-3 -8 M0 -5L3 -8 M0 -9L-2 -11 M0 -9L2 -11"/>
    </g>)}
  </g>;
}

export function WinterSceneDecor() {
  const ref = useRef<HTMLSpanElement>(null);
  const id = useId();
  useWinterMotion(ref);
  return <span ref={ref} className="winter-scene-decor" aria-hidden="true" data-testid="winter-scene-decor">
    <svg className="winter-bough" viewBox="0 0 220 170">
      <defs>
        <linearGradient id={id+"needle"} x1="0" x2="1" y1="0" y2="1"><stop stopColor="#f5d2ff"/><stop offset=".45" stopColor="#8e6eaf"/><stop offset="1" stopColor="#321847"/></linearGradient>
        <radialGradient id={id+"glass"} cx=".32" cy=".2" r=".82"><stop stopColor="#fff0ff" stopOpacity=".94"/><stop offset=".28" stopColor="#ec94ff" stopOpacity=".6"/><stop offset=".72" stopColor="#79257d" stopOpacity=".8"/><stop offset="1" stopColor="#30133d"/></radialGradient>
      </defs>
      <g fill="none" strokeLinecap="round">
        {Array.from({length:5}, (_,b) => {
          const angle=8+b*12, len=102-b*9;
          return <g key={b} transform={`translate(${b*6} ${-6+b*8}) rotate(${angle})`}>
            <path d={`M-12 0 H${len+12}`} stroke="#72537c" strokeWidth="4"/>
            {Array.from({length:21},(_,i)=> {
              const x=i*len/21, d=27*(1-i/25);
              return <g key={i} stroke={`url(#${id}needle)`} strokeWidth={2-i*.025}><path d={`M${x} 0 q10 -4 23 -${d} M${x} 0 q10 4 23 ${d}`}/></g>
            })}
          </g>
        })}
      </g>
      <g className="winter-bauble" data-winter-motion="sway">
        <path d="M84 34V72" stroke="#f6caff" strokeWidth="1.5"/>
        <path d="M84 72c-15-17-31-3 0 7 31-10 15-24 0-7" fill="#db50bd" stroke="#fba2ee" strokeWidth="1.2"/>
        <rect x="78" y="77" width="12" height="8" rx="2" fill="#f3c5ed"/>
        <circle cx="84" cy="106" r="23" fill={`url(#${id}glass)`} stroke="#ffd6ff" strokeWidth="1.4"/>
        <ellipse cx="76" cy="95" rx="7" ry="3" fill="#fff" opacity=".6" transform="rotate(-35 76 95)"/>
        <g color="#fff4ff" data-winter-motion="twinkle" data-phase=".2"><Snowflake x={84} y={106} size={1.3}/></g>
      </g>
      {Array.from({length:9},(_,i)=><circle key={i} className="winter-light" data-winter-motion="twinkle" data-phase={i/9} cx={14+i*12} cy={12+Math.sin(i*.65)*8+i*3} r="2.6" fill={i%3===0?"#fff1c8":"#ff8ade"}/>)}
    </svg>
    <svg className="winter-crystals" viewBox="0 0 100 120">
      <defs><linearGradient id={id+"ice"} x1="0" x2="1" y1="0" y2="1"><stop stopColor="#ffe5ff"/><stop offset=".4" stopColor="#ce78f8"/><stop offset="1" stopColor="#592583" stopOpacity=".6"/></linearGradient></defs>
      <g data-winter-motion="twinkle" data-phase=".45" className="winter-crystal-shine">
        {[[14,20,45],[48,7,92],[77,27,64]].map(([x,y,h],i)=><g key={i} transform={`translate(${x} ${y})`}><path d={`M0 16L12 0 24 16 24 ${h} 0 ${h}Z`} fill={`url(#${id}ice)`} stroke="#eac4ff"/><path d={`M12 0V${h} M0 16L12 25 24 16`} stroke="#fff1ff" strokeOpacity=".7" fill="none"/></g>)}
      </g>
    </svg>
    {Array.from({length:12},(_,i)=><span key={i} className="winter-flake" data-winter-motion="snow" data-phase={i/12} style={{left:`${(i*37+9)%96}%`,top:`${(i*23+9)%90}%`,width: i%3===0?18:9}}>
      <svg viewBox="0 0 28 28"><Snowflake x={14} y={14} size={1}/></svg>
    </span>)}
  </span>;
}

export function WinterCardFrost() {
  const ref = useRef<HTMLSpanElement>(null);
  useWinterMotion(ref);
  return <span className="winter-card-frost" aria-hidden="true" ref={ref}>
    <svg viewBox="0 0 100 80" preserveAspectRatio="none" data-winter-motion="frost"><g color="#f0c9ff"><Snowflake x={7} y={7} size={1.6}/><Snowflake x={89} y={13} size={.85}/><Snowflake x={94} y={73} size={1.1}/></g></svg>
  </span>;
}

export function WinterCreateOrbit() {
  const ref = useRef<HTMLSpanElement>(null);
  useWinterMotion(ref);
  return <span className="winter-create-orbit" aria-hidden="true" ref={ref}>
    <svg viewBox="0 0 80 80" data-winter-motion="orbit">
      <ellipse cx="40" cy="40" rx="36" ry="22" transform="rotate(-24 40 40)" fill="none" stroke="#fcb4ff" strokeWidth="1.1" strokeDasharray="84 40" />
      <ellipse cx="40" cy="40" rx="35" ry="23" transform="rotate(32 40 40)" fill="none" stroke="#dc68f7" strokeWidth=".8" />
      <circle cx="68" cy="19" r="2.5" fill="#fff0ff"/>
    </svg>
  </span>;
}
