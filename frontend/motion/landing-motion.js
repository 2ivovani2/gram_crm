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
  if (!svg || !from || !to) return { refresh: () => {}, destroy: () => {} };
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
  return { refresh: measure, destroy: () => resize.disconnect() };
}

export function initLandingMotion() {
  const preference = matchMedia("(prefers-reduced-motion: reduce)");
  const beamScenes = [...document.querySelectorAll("[data-beam-scene]")];
  const beams = beamScenes.map(initMeasuredBeam);
  const sync = () => beamScenes.forEach((node) => node.classList.toggle("is-visible", node.dataset.visible === "true" && !document.hidden && !preference.matches));
  const beamVisibility = new IntersectionObserver((entries) => {
    entries.forEach((entry) => { entry.target.dataset.visible = String(entry.isIntersecting); }); sync();
  });
  beamScenes.forEach((node) => beamVisibility.observe(node));
  let context;
  const mount = () => {
    context?.revert(); beams.forEach((beam) => beam.refresh()); sync();
    if (preference.matches) return;
    context = gsap.context(() => {
      gsap.from("[data-hero-line]", { y: 38, opacity: 0, duration: .95, stagger: .12, ease: "power4.out" });
      gsap.from("[data-hero-card]", { y: 45, opacity: 0, duration: .65, stagger: .12, ease: "power3.out",
        onComplete: () => beams.forEach((beam) => beam.refresh()) });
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

  };
  mount();
  document.addEventListener("visibilitychange", sync);
  preference.addEventListener("change", mount);
  return () => {
    context?.revert(); beams.forEach((beam) => beam.destroy()); beamVisibility.disconnect();
    document.removeEventListener("visibilitychange", sync);
    preference.removeEventListener("change", mount);
  };
}
