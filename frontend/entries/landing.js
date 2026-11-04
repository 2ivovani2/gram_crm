import "../styles/landing.css";
import { initMarketingAccordion } from "../ui/marketing-components.js";
import { initLandingMotion } from "../motion/landing-motion.js";

initMarketingAccordion();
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

// The sample only swaps illustrative copy; it never sends Telegram messages.
const example = document.querySelector("[data-hello-demo]");
const exampleSteps = {
  intro: ["Рады<br>знакомству", "Привет, <mark>Мария</mark>!<br>Теперь вы часть нашего канала.", "Вот главное, с чего стоит начать.", "Сразу после заявки · пример приветствия"],
  guide: ["Начните<br>с главного", "Мария, собрали полезное в одном месте.", "Рубрики, лучшие материалы и ответы на частые вопросы.", "Через 15 минут · пример следующего сообщения"],
  contact: ["Останемся<br>на связи", "Как вам первые материалы, <mark>Мария</mark>?", "Если остались вопросы — напишите нам. Мы рядом.", "Через 1 день · пример следующего сообщения"],
};
example?.querySelectorAll("[data-example-step]").forEach((button) => {
  button.addEventListener("click", () => {
    const values = exampleSteps[button.dataset.exampleStep];
    if (!values) return;
    example.querySelectorAll("[data-example-step]").forEach((item) => item.setAttribute("aria-pressed", String(item === button)));
    example.querySelector(".m-message__media > span").innerHTML = values[0];
    example.querySelector(".m-message > p").innerHTML = values[1];
    example.querySelector(".m-message blockquote").textContent = values[2];
    example.querySelector("[data-example-caption]").textContent = values[3];
  });
});

// These product examples are local illustrations, never Telegram/API mutations.
const stage = document.querySelector("[data-ecosystem-demo]");
const demoTabs = [...(stage?.querySelectorAll("[data-ecosystem-tab]") || [])];
const selectDemo = (tab) => {
  demoTabs.forEach(item => { const selected = item === tab; item.setAttribute("aria-selected", String(selected)); item.tabIndex = selected ? 0 : -1; });
  stage.querySelectorAll("[data-ecosystem-panel]").forEach(panel => { panel.hidden = panel.dataset.ecosystemPanel !== tab.dataset.ecosystemTab; });
};
demoTabs.forEach((tab,index) => {
  tab.addEventListener("click", () => selectDemo(tab));
  tab.addEventListener("keydown", event => {
    if (!["ArrowLeft","ArrowRight","Home","End"].includes(event.key)) return;
    event.preventDefault(); const next = event.key === "Home" ? 0 : event.key === "End" ? demoTabs.length - 1 : (index + (event.key === "ArrowRight" ? 1 : -1) + demoTabs.length) % demoTabs.length;
    selectDemo(demoTabs[next]); demoTabs[next].focus();
  });
});
stage?.querySelector("[data-demo-name]")?.addEventListener("input", event => { stage.querySelector("[data-demo-reader]").textContent = event.target.value.trim() || "друг"; });
stage?.querySelectorAll("[data-demo-partners]").forEach(button => button.addEventListener("click", () => {
  stage.querySelectorAll("[data-demo-partners]").forEach(item => item.setAttribute("aria-pressed",String(item === button)));
  stage.querySelectorAll("[data-demo-partners-view]").forEach(panel => panel.hidden = panel.dataset.demoPartnersView !== button.dataset.demoPartners);
}));
stage?.querySelectorAll("[data-demo-period]").forEach(button => button.addEventListener("click", () => {
  stage.querySelectorAll("[data-demo-period]").forEach(item => item.setAttribute("aria-pressed",String(item === button)));
  stage.querySelector("[data-demo-view-period]").textContent = button.textContent;
  stage.querySelector("[data-demo-view-value]").textContent = {24:"5 840",48:"8 460",72:"10 920"}[button.dataset.demoPeriod];
  stage.querySelectorAll(".ecosystem-report__bars i").forEach((bar,index) => bar.style.setProperty("--bar",`${28 + index * 9 + Number(button.dataset.demoPeriod) / 4}%`));
}));
