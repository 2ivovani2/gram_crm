import gsap from "gsap";
import { ScrollTrigger } from "gsap/ScrollTrigger";

gsap.registerPlugin(ScrollTrigger);

export function initLandingMotion() {
  const preference = matchMedia("(prefers-reduced-motion: reduce)");
  const scene = document.querySelector("[data-brand-stage]");
  const art = scene?.querySelector("[data-mascot-art]");
  const poster = scene?.querySelector("[data-mascot-poster]");
  const canvas = scene?.querySelector("[data-mascot-animation]");
  let context;
  let observer;
  let player;
  let loading = false;
  let visible = false;
  let disposed = false;
  let request;
  let generation = 0;
  const showPoster = () => {
    if (canvas) canvas.hidden = true;
    if (poster) poster.hidden = false;
  };
  const sync = () => {
    if (player) visible && !document.hidden && !preference.matches ? player.play() : player.pause();
    else if (visible && !document.hidden && !preference.matches) loadSticker();
  };
  const loadSticker = async () => {
    if (loading || disposed || !canvas || !art?.dataset.animationSrc) return;
    loading = true;
    const attempt = generation;
    request = new AbortController();
    try {
      const [module, response] = await Promise.all([
        import("lottie-web/build/player/lottie_light.js"), fetch(art.dataset.animationSrc, { signal: request.signal, credentials: "omit" }),
      ]);
      if (!response.ok) throw new Error("Mascot unavailable");
      const animationData = await response.json();
      if (disposed || attempt !== generation || preference.matches) return;
      player = module.default.loadAnimation({ container: canvas, renderer: "svg", loop: true,
        autoplay: false, animationData, rendererSettings: { progressiveLoad: true } });
      player.addEventListener("DOMLoaded", () => {
        if (disposed || attempt !== generation || preference.matches) return;
        canvas.hidden = false; poster.hidden = true; sync();
      });
      player.addEventListener("data_failed", showPoster);
    } catch {
      if (attempt === generation) showPoster();
    }
    // One bounded attempt per preference generation; a failed asset stays static.
  };
  const mount = () => {
    generation += 1;
    request?.abort(); player?.destroy(); player = null; loading = false;
    context?.revert(); observer?.disconnect(); showPoster();
    if (preference.matches || disposed) return;
    context = gsap.context(() => {
      gsap.utils.toArray("[data-reveal], [data-product-stage]").forEach((element) => {
        gsap.from(element, { y: 24, duration: .7, ease: "power3.out",
          scrollTrigger: { trigger: element, start: "top 90%", once: true } });
      });
      const line = document.querySelector("[data-flow-track] .flow-track__line i");
      if (line) gsap.to(line, { scaleX: 1, ease: "none", scrollTrigger: {
        trigger: "[data-flow-track]", start: "top 82%", end: "bottom 60%", scrub: .5,
      } });
    }, document.querySelector(".gramly-home"));
    if (scene) {
      observer = new IntersectionObserver(([entry]) => { visible = entry.isIntersecting; sync(); });
      observer.observe(scene);
    }
  };
  mount();
  document.addEventListener("visibilitychange", sync);
  preference.addEventListener("change", mount);
  return () => {
    disposed = true; generation += 1; request?.abort();
    observer?.disconnect(); player?.destroy(); context?.revert();
    document.removeEventListener("visibilitychange", sync);
    preference.removeEventListener("change", mount);
  };
}
