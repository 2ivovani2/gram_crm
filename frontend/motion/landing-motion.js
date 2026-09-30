import Lenis from "lenis";
import gsap from "gsap";
import { ScrollTrigger } from "gsap/ScrollTrigger";

gsap.registerPlugin(ScrollTrigger);

export function initLandingMotion() {
  const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduced) return () => {};

  document.documentElement.classList.add("js-enhanced");
  const lenis = new Lenis({ duration: .95, smoothWheel: true, wheelMultiplier: .82 });
  const raf = (time) => lenis.raf(time * 1000);
  gsap.ticker.add(raf);
  gsap.ticker.lagSmoothing(0);
  lenis.on("scroll", ScrollTrigger.update);

  const context = gsap.context(() => {
    gsap.utils.toArray("[data-reveal]").forEach((heading) => gsap.from(heading, {
      y: 38, opacity: 0, duration: .82, ease: "power3.out",
      scrollTrigger: { trigger: heading, start: "top 90%", once: true },
    }));

    const stage = document.querySelector("[data-brand-stage]");
    if (stage) {
      const cards = stage.querySelectorAll("[data-stage-item]");
      const mascot = stage.querySelector("[data-stage-mascot]");
      const signal = stage.querySelector("[data-signal-path]");
      const signalLength = signal?.getTotalLength() || 0;
      gsap.set([cards, mascot], { opacity: 0 });
      if (signal) gsap.set(signal, { strokeDasharray: signalLength, strokeDashoffset: signalLength });
      gsap.timeline({ defaults: { ease: "power3.out" }, delay: .15 })
        .fromTo(mascot, { scale: .78 }, { scale: 1, opacity: 1, duration: .6 })
        .to(signal, { strokeDashoffset: 0, duration: 1.05, ease: "power2.inOut" }, "<+.1")
        .fromTo(cards, { y: 22 }, { y: 0, opacity: 1, duration: .46, stagger: .1 }, "<+.18");
      gsap.to(".hero-mascot__halo", { scale: 1.045, repeat: -1, yoyo: true, duration: 2.4, ease: "sine.inOut" });
      cards.forEach((card, index) => gsap.to(card, {
        y: index % 2 ? 6 : -6,
        repeat: -1,
        yoyo: true,
        duration: 3.2 + index * .2,
        ease: "sine.inOut",
      }));
    }

    gsap.utils.toArray("[data-product-stage]").forEach((product) => gsap.from(product, {
      y: 46, opacity: 0, duration: .82, ease: "power3.out",
      scrollTrigger: { trigger: product, start: "top 84%", once: true },
    }));

    gsap.utils.toArray(".view-bars i").forEach((bar) => gsap.from(bar, {
      scaleX: 0,
      transformOrigin: "left center",
      duration: .75,
      ease: "power2.out",
      scrollTrigger: { trigger: bar, start: "top 88%", once: true },
    }));

    const flowLine = document.querySelector("[data-flow-track] .flow-track__line i");
    if (flowLine) gsap.to(flowLine, {
      scaleX: 1,
      ease: "none",
      scrollTrigger: { trigger: "[data-flow-track]", start: "top 78%", end: "bottom 64%", scrub: .5 },
    });

    [".product-facts", ".flow-track", ".lesson-library", ".choose-grid"].forEach((selector) => {
      const group = document.querySelector(selector);
      if (!group) return;
      gsap.from(group.children, {
        y: 24,
        opacity: 0,
        stagger: .07,
        duration: .55,
        ease: "power2.out",
        scrollTrigger: { trigger: group, start: "top 88%", once: true },
      });
    });
  });

  let timer = 0;
  const refresh = () => { clearTimeout(timer); timer = window.setTimeout(() => ScrollTrigger.refresh(), 120); };
  window.addEventListener("resize", refresh, { passive: true });
  window.addEventListener("load", refresh, { once: true });
  return () => { clearTimeout(timer); window.removeEventListener("resize", refresh); context.revert(); lenis.destroy(); gsap.ticker.remove(raf); document.documentElement.classList.remove("js-enhanced"); };
}
