import "../styles/landing.css";
import { initCommonUI } from "../ui/common.js";
import { initLandingMotion } from "../motion/landing-motion.js";

initCommonUI();
const nav = document.querySelector("[data-landing-nav]");
const toggle = document.querySelector("[data-nav-toggle]");
const links = document.querySelector("[data-nav-links]");
const syncNav = () => nav?.classList.toggle("is-scrolled", scrollY > 18);
const closeMenu = (restoreFocus = false) => {
  const wasOpen = toggle?.getAttribute("aria-expanded") === "true";
  links?.classList.remove("is-open");
  toggle?.setAttribute("aria-expanded", "false");
  toggle?.setAttribute("aria-label", "Открыть меню");
  if (restoreFocus && wasOpen) toggle.focus();
};
const onKeydown = (event) => {
  if (event.key === "Escape") closeMenu(true);
};
syncNav();
addEventListener("scroll", syncNav, { passive: true });
toggle?.addEventListener("click", () => {
  const open = links.classList.toggle("is-open");
  toggle.setAttribute("aria-expanded", String(open));
  toggle.setAttribute("aria-label", open ? "Закрыть меню" : "Открыть меню");
});
links?.querySelectorAll("a").forEach((link) => link.addEventListener("click", () => closeMenu()));
addEventListener("keydown", onKeydown);

document.querySelectorAll("[data-ui='faq']").forEach((item, index) => {
  const button = item.querySelector("button");
  const panel = item.querySelector("div");
  panel.id = `landing-answer-${index}`;
  panel.setAttribute("aria-hidden", "true");
  button.setAttribute("aria-controls", panel.id);
  button.addEventListener("click", () => panel.setAttribute("aria-hidden", String(button.getAttribute("aria-expanded") !== "true")));
});

const library = document.querySelector("[data-learning-library]");
const player = library?.querySelector("[data-learning-player]");
const feedback = library?.querySelector("[data-learning-feedback]");
const retry = library?.querySelector("[data-learning-retry]");
const resetLessonFeedback = () => {
  if (feedback) feedback.textContent = "Показываем реальные экраны и один законченный сценарий за ролик.";
  if (retry) retry.hidden = true;
};
const lessonFailed = () => {
  if (feedback) feedback.textContent = "Не удалось загрузить урок. Попробуйте ещё раз или выберите другой урок.";
  if (retry) retry.hidden = false;
};
player?.addEventListener("error", lessonFailed);
player?.querySelector("source")?.addEventListener("error", lessonFailed);
retry?.addEventListener("click", () => { resetLessonFeedback(); player?.load(); });
library?.querySelectorAll("[data-learning-lesson]").forEach((lesson) => {
  lesson.setAttribute("aria-pressed", String(lesson.classList.contains("is-active")));
  lesson.addEventListener("click", () => {
    if (!player || lesson.classList.contains("is-active")) return;
    player.pause();
    resetLessonFeedback();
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
  if (button && periods.contains(button)) selectPeriod(button.dataset.priceMonths);
});
