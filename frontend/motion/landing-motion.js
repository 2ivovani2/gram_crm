import gsap from "gsap";
import { ScrollTrigger } from "gsap/ScrollTrigger";
import thumbUrl from "../assets/landing/crocosaurus-thumb.json?url";
import giftUrl from "../assets/landing/crocosaurus-gift.json?url";

gsap.registerPlugin(ScrollTrigger);

export function initLandingMotion() {
  const preference = matchMedia("(prefers-reduced-motion: reduce)");
  const controls = [...document.querySelectorAll("[data-motion-toggle]")];
  const mascots = [...document.querySelectorAll("[data-mascot]")].map(node => ({ node, animation: null, visible: false, loading: false }));
  let player;
  let disposed = false;
  let paused = false;
  const sync = () => {
    controls.forEach(button => {
      button.hidden = false;
      button.disabled = preference.matches;
      button.setAttribute("aria-pressed", String(paused));
      button.setAttribute("aria-label", preference.matches ? "Движение уменьшено" : paused ? "Продолжить анимацию маскотов" : "Приостановить анимацию маскотов");
      button.textContent = preference.matches ? "Без движения" : paused ? "Продолжить" : "Пауза";
    });
    mascots.forEach(({ animation, visible }) => {
      if (!animation) return;
      if (preference.matches) animation.goToAndStop(35, true);
      else if (paused || document.hidden || !visible) animation.pause();
      else animation.play();
    });
  };
  const load = async mascot => {
    if (mascot.loading || disposed) return;
    mascot.loading = true;
    try {
      player ||= import("lottie-web/build/player/lottie_light");
      const { default: lottie } = await player;
      if (disposed) return;
      const container = document.createElement("div");
      container.className = "g-mascot__animation";
      container.setAttribute("aria-hidden", "true");
      mascot.node.append(container);
      const animation = lottie.loadAnimation({ container, renderer: "svg", loop: true, autoplay: false,
        path: mascot.node.dataset.mascot === "gift" ? giftUrl : thumbUrl,
        rendererSettings: { progressiveLoad: false, preserveAspectRatio: "xMidYMid meet" } });
      mascot.animation = animation;
      animation.addEventListener("DOMLoaded", () => {
        if (disposed) return;
        mascot.node.classList.add("is-loaded");
        sync();
      });
      animation.addEventListener("data_failed", () => {
        // The reserved image remains visible if the animation cannot load.
        mascot.node.classList.remove("is-loaded");
        animation.destroy();
        mascot.animation = null;
      });
    } catch {
      // A failed optional player must not hide the server-rendered mascot.
      mascot.node.classList.remove("is-loaded");
    }
  };
  const observer = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      const mascot = mascots.find(item => item.node === entry.target);
      mascot.visible = entry.isIntersecting;
      if (mascot.visible) void load(mascot);
    });
    sync();
  });
  mascots.forEach(({ node }) => observer.observe(node));
  const toggle = () => { paused = !paused; sync(); };
  controls.forEach(button => button.addEventListener("click", toggle));
  document.addEventListener("visibilitychange", sync);
  preference.addEventListener("change", sync);

  const motion = gsap.matchMedia();
  motion.add("(prefers-reduced-motion: no-preference)", () => {
    document.querySelectorAll("[data-reveal]").forEach(element => {
      gsap.from(element, { y: 24, opacity: 0, duration: .6, ease: "power2.out",
        scrollTrigger: { trigger: element, start: "top 92%", once: true }, clearProps: "transform,opacity" });
    });
  });
  motion.add("(min-width: 768px) and (prefers-reduced-motion: no-preference)", () => {
    document.querySelectorAll("[data-parallax]").forEach(element => {
      const distance = Number(element.dataset.parallax);
      gsap.fromTo(element, { y: distance }, { y: -distance, ease: "none",
        scrollTrigger: { trigger: element.closest("[data-lottie-scene]"), start: "top bottom", end: "bottom top", scrub: .5 } });
    });
  });
  sync();
  return () => {
    disposed = true;
    motion.revert();
    observer.disconnect();
    mascots.forEach(({ animation }) => animation?.destroy());
    controls.forEach(button => button.removeEventListener("click", toggle));
    document.removeEventListener("visibilitychange", sync);
    preference.removeEventListener("change", sync);
  };
}
