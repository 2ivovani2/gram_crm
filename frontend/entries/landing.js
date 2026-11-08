import "../styles/landing.css";
import { initLandingMotion } from "../motion/landing-motion.js";

const nav = document.querySelector("[data-landing-nav]");
const toggle = nav?.querySelector("[data-nav-toggle]");
const links = nav?.querySelector("[data-nav-links]");
const closeMenu = (restoreFocus = false) => {
  const wasOpen = toggle?.getAttribute("aria-expanded") === "true";
  links?.classList.remove("is-open");
  toggle?.setAttribute("aria-expanded", "false");
  toggle?.setAttribute("aria-label", "Открыть меню");
  if (restoreFocus && wasOpen) toggle.focus();
};
const toggleMenu = () => {
  const open = toggle.getAttribute("aria-expanded") !== "true";
  links.classList.toggle("is-open", open);
  toggle.setAttribute("aria-expanded", String(open));
  toggle.setAttribute("aria-label", open ? "Закрыть меню" : "Открыть меню");
};
const onKeydown = event => { if (event.key === "Escape") closeMenu(true); };
const onLink = event => { if (event.target.closest("a")) closeMenu(); };
nav?.classList.add("is-enhanced");
if (toggle) toggle.hidden = false;
toggle?.addEventListener("click", toggleMenu);
links?.addEventListener("click", onLink);
addEventListener("keydown", onKeydown);

const cleanupMotion = initLandingMotion();
const dispose = event => {
  if (event.persisted) return;
  cleanupMotion();
  toggle?.removeEventListener("click", toggleMenu);
  links?.removeEventListener("click", onLink);
  removeEventListener("keydown", onKeydown);
  removeEventListener("pagehide", dispose);
};
addEventListener("pagehide", dispose);
