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
const dispose = event => {
  if (event.persisted) return;
  cleanupMotion();
  toggle?.removeEventListener("click", toggleMenu);
  links?.removeEventListener("click", onLink);
  removeEventListener("keydown", onKeydown);
  removeEventListener("pagehide", dispose);
};
addEventListener("pagehide", dispose);
