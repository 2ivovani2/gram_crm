import gsap from "gsap";
import { ScrollTrigger } from "gsap/ScrollTrigger";
gsap.registerPlugin(ScrollTrigger);
/*!
 * Measured connector adapted from Klyv Animated Beam, discovered on 21st:
 * https://21st.dev/@klyv-ui/components/klyv-animated-beam
 * https://github.com/Klyv-UI/klyv/blob/main/src/components/AnimatedBeam/AnimatedBeam.tsx
 * MIT License — Copyright (c) 2026 Klyv contributors
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */
function initMeasuredBeam(scene) {
  const svg = scene?.querySelector("[data-beam-svg]");
  const from = scene?.querySelector("[data-beam-from] > span");
  const to = scene?.querySelector("[data-beam-to] > span");
  if (!svg || !from || !to) return () => {};
  const measure = () => {
    const box = scene.getBoundingClientRect();
    const start = from.getBoundingClientRect();
    const end = to.getBoundingClientRect();
    const x1 = start.left - box.left + start.width / 2;
    const y1 = start.top - box.top + start.height / 2;
    const x2 = end.left - box.left + end.width / 2;
    const y2 = end.top - box.top + end.height / 2;
    const span = Math.hypot(x2 - x1, y2 - y1) || 1;
    const controlX = (x1 + x2) / 2 + (y2 - y1) / span * 35;
    const controlY = (y1 + y2) / 2 - (x2 - x1) / span * 35;
    const path = `M ${x1},${y1} Q ${controlX},${controlY} ${x2},${y2}`;
    svg.setAttribute("viewBox", `0 0 ${box.width} ${box.height}`);
    svg.querySelectorAll("path").forEach((node) => node.setAttribute("d", path));
    const beam = svg.querySelector("[data-beam-pulse]");
    const length = Math.ceil(beam.getTotalLength());
    beam.setAttribute("stroke-dasharray", `36 ${length}`);
    beam.style.setProperty("--beam-start", "36");
    beam.style.setProperty("--beam-end", String(-length));
  };
  const resize = new ResizeObserver(measure);
  [scene, from, to].forEach((node) => resize.observe(node));
  measure();
  return () => resize.disconnect();
}

export function initLandingMotion() {
  const preference = matchMedia("(prefers-reduced-motion: reduce)");
  const scene = document.querySelector("[data-brand-stage]");
  const beamScenes = [...document.querySelectorAll("[data-beam-scene]")];
  const cleanupBeams = beamScenes.map(initMeasuredBeam);
  const beamVisibility = new IntersectionObserver((entries) => entries.forEach((entry) => { entry.target.dataset.visible = String(entry.isIntersecting); sync(); }));
  beamScenes.forEach((node) => beamVisibility.observe(node));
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
    beamScenes.forEach((node) => node.classList.toggle("is-visible", node.dataset.visible === "true" && !document.hidden && !preference.matches));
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
    if (preference.matches || disposed) { sync(); return; }
    context = gsap.context(() => {
      gsap.from("[data-hero-line]", { y: 38, opacity: 0, duration: .95, stagger: .12, ease: "power4.out" });
      gsap.utils.toArray("[data-reveal]").forEach((element) => {
        if (element.closest("[data-reveal-group]")) return;
        gsap.from(element, { y: element.matches(".m-workbench") ? 45 : 26,
          opacity: 0, duration: .85, ease: "power3.out", scrollTrigger: {
            trigger: element, start: "top 92%", once: true,
          } });
      });
      document.querySelectorAll("[data-reveal-group]").forEach((group) => {
        gsap.from(group.querySelectorAll("[data-reveal]"), { y: 36, opacity: 0,
          duration: .85, stagger: .1, ease: "power3.out", scrollTrigger: {
            trigger: group, start: "top 88%", once: true,
          } });
      });
      const workflow = document.querySelector("[data-workflow]");
      const progress = workflow?.querySelector("[data-timeline-progress]");
      if (progress) gsap.to(progress, { scaleY: 1, ease: "none", scrollTrigger: {
        trigger: workflow, start: "top 15%", end: "bottom 65%", scrub: .45,
      } });
      document.querySelectorAll("[data-workflow-step]").forEach((step) => {
        ScrollTrigger.create({ trigger: step, start: "top 65%", end: "bottom 35%",
          onToggle: (state) => step.classList.toggle("is-active", state.isActive || state.progress === 1) });
      });
      document.querySelectorAll(".m-mini-chart").forEach((chart) => {
        gsap.from(chart.querySelectorAll("i"), { scaleX: 0, duration: .9, stagger: .12,
          ease: "power3.out", scrollTrigger: { trigger: chart, start: "top 90%", once: true } });
      });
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
    observer?.disconnect(); player?.destroy(); context?.revert(); cleanupBeams.forEach((cleanup) => cleanup()); beamVisibility.disconnect();
    document.removeEventListener("visibilitychange", sync);
    preference.removeEventListener("change", mount);
  };
}
