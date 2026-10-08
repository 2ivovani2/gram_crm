import "../styles/landing.css";
import { initCommonUI } from "../ui/common.js";
import { initLandingMotion } from "../motion/landing-motion.js";

initCommonUI();
const nav = document.querySelector("[data-landing-nav]");
const toggle = document.querySelector("[data-nav-toggle]");
const links = document.querySelector("[data-nav-links]");
const syncNav = () => nav?.classList.toggle("is-scrolled", scrollY > 18);
const closeMenu = () => {
  links?.classList.remove("is-open");
  toggle?.setAttribute("aria-expanded", "false");
  toggle?.setAttribute("aria-label", "Открыть меню");
};
const onKeydown = (event) => {
  if (event.key === "Escape") closeMenu();
};
syncNav();
addEventListener("scroll", syncNav, { passive: true });
toggle?.addEventListener("click", () => {
  const open = links.classList.toggle("is-open");
  toggle.setAttribute("aria-expanded", String(open));
  toggle.setAttribute("aria-label", open ? "Закрыть меню" : "Открыть меню");
});
links?.querySelectorAll("a").forEach((link) => link.addEventListener("click", closeMenu));
addEventListener("keydown", onKeydown);

const library = document.querySelector("[data-learning-library]");
const player = library?.querySelector("[data-learning-player]");
library?.querySelectorAll("[data-learning-lesson]").forEach((lesson) => {
  lesson.setAttribute("aria-pressed", String(lesson.classList.contains("is-active")));
  lesson.addEventListener("click", () => {
    if (!player || lesson.classList.contains("is-active")) return;
    player.pause();
    player.querySelector("source").src = lesson.dataset.src;
    player.poster = lesson.dataset.poster;
    player.setAttribute("aria-label", lesson.dataset.title);
    library.querySelector("[data-learning-number]").textContent = `${lesson.dataset.number} · УРОК`;
    library.querySelector("[data-learning-title]").textContent = lesson.dataset.title;
    library.querySelector("[data-learning-duration]").textContent = `${lesson.dataset.duration} сек.`;
    library.querySelectorAll("[data-learning-lesson]").forEach((item) => {
      const active = item === lesson;
      item.classList.toggle("is-active", active);
      item.setAttribute("aria-pressed", String(active));
    });
    player.load();
  });
});

const cleanupMotion = initLandingMotion();
addEventListener("pagehide", () => {
  cleanupMotion();
  removeEventListener("scroll", syncNav);
  removeEventListener("keydown", onKeydown);
}, { once: true });

const periods = document.querySelector("[data-price-periods]");
const offers = [...document.querySelectorAll("[data-price-offer]")];
const selectPeriod = (months) => {
  offers.forEach((offer) => { offer.hidden = offer.dataset.priceOffer !== months; });
  periods?.querySelectorAll("button").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.priceMonths === months));
  });
};
if (offers.length) selectPeriod(offers[0].dataset.priceOffer);
periods?.addEventListener("click", (event) => {
  const button = event.target.closest("[data-price-months]");
  if (button) selectPeriod(button.dataset.priceMonths);
});
