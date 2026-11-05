import gsap from "gsap";

/*!
 * 21st component adaptations for the existing server-rendered marketing stack:
 * Bento Grid / Timeline / Card Spotlight — Manu Arora (Aceternity UI), MIT:
 * https://21st.dev/@manuarora700/components/bento-grid
 * https://21st.dev/@manuarora700/components/timeline
 * https://ui.aceternity.com/registry/{bento-grid,timeline,card-spotlight}.json
 * Interactive Hover Button — Copyright (c) Magic UI, MIT:
 * https://21st.dev/@dillionverma/components/interactive-hover-button
 * https://github.com/magicuidesign/magicui/blob/main/apps/www/registry/magicui/interactive-hover-button.tsx
 * Arc Tabs — Copyright (c) 2026 Elia Kuratli, MIT:
 * https://21st.dev/@kuratlielia/components/tabs
 * https://github.com/kuratlielia/arc-library/blob/main/LICENSE
 * Accordion — Copyright (c) 2023 shadcn, MIT:
 * https://21st.dev/@shadcn/components/accordion
 * https://github.com/shadcn-ui/ui/blob/main/apps/v4/registry/new-york-v4/ui/accordion.tsx
 *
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

/**
 * Shared selection and directional panel feedback adapted from Arc Tabs,
 * inspected through21st: https://21st.dev/@kuratlielia/components/tabs
 * https://github.com/kuratlielia/arc-library/blob/main/registry/components/tabs/tabs.tsx
 * MIT. Existing semantic Django/GSAP replaces React/Radix/Motion dependencies.
 */
export function initProductDemo(root = document) {
  if (!root) return () => {};
  const tabs = [...root.querySelectorAll("[data-demo-tab]")];
  const panels = [...root.querySelectorAll("[data-demo-panel]")];
  const list = root.querySelector('[role="tablist"]');
  const selection = root.querySelector("[data-demo-selection]");
  const preference = matchMedia("(prefers-reduced-motion: reduce)");
  const handlers = [];
  let active = tabs.find(tab => tab.getAttribute("aria-selected") === "true") || tabs[0];
  const moveSelection = (animate = true) => {
    if (!selection || !active || !list) return;
    const frame = list.getBoundingClientRect();
    const box = active.getBoundingClientRect();
    gsap.to(selection, { x:box.left - frame.left, width:box.width,
      duration:animate && !preference.matches ? .24 : 0, ease:"power3.out", overwrite:true });
  };
  const stopPanels = () => {
    gsap.killTweensOf(panels);
    gsap.set(panels, { clearProps:"transform,opacity" });
  };
  const select = (tab, focus = false) => {
    const direction = tabs.indexOf(tab) >= tabs.indexOf(active) ? 1 : -1;
    active = tab;
    tabs.forEach(item => {
      const selected = item === tab;
      item.setAttribute("aria-selected", String(selected));
      item.tabIndex = selected ? 0 : -1;
    });
    stopPanels();
    panels.forEach(panel => { panel.hidden = panel.dataset.demoPanel !== tab.dataset.demoTab; });
    const panel = panels.find(item => !item.hidden);
    if (panel && !preference.matches) gsap.fromTo(panel, { x:direction * 8, opacity:.35 },
      { x:0, opacity:1, duration:.24, ease:"power3.out", clearProps:"transform,opacity", overwrite:true });
    moveSelection();
    if (focus) tab.focus();
  };
  tabs.forEach((tab,index) => {
    const click = () => { if (tab !== active) select(tab); };
    const key = event => {
      if (!["ArrowLeft","ArrowRight","Home","End"].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1
        : (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
      select(tabs[next],true);
    };
    tab.addEventListener("click",click); tab.addEventListener("keydown",key);
    handlers.push(() => { tab.removeEventListener("click",click); tab.removeEventListener("keydown",key); });
  });
  const preferenceChanged = () => { stopPanels(); moveSelection(false); };
  preference.addEventListener("change",preferenceChanged);
  const observer = new ResizeObserver(() => moveSelection(false));
  if (list) { observer.observe(list); list.classList.add("is-enhanced"); }
  tabs.forEach(tab => observer.observe(tab));
  moveSelection(false);
  return () => {
    handlers.forEach(remove => remove()); observer.disconnect(); stopPanels();
    gsap.killTweensOf(selection); preference.removeEventListener("change",preferenceChanged);
  };
}

export function initMarketingAccordion(root = document) {
  root.querySelectorAll("[data-marketing-accordion]").forEach((accordion) => {
    const buttons = [...accordion.querySelectorAll("button[aria-controls]")];
    buttons.forEach((button, index) => {
      button.addEventListener("click", () => {
        const open = button.getAttribute("aria-expanded") !== "true";
        buttons.forEach((item) => {
          const expanded = item === button && open;
          item.setAttribute("aria-expanded", String(expanded));
          document.getElementById(item.getAttribute("aria-controls"))?.setAttribute("aria-hidden", String(!expanded));
        });
      });
      button.addEventListener("keydown", (event) => {
        if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const next = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1
          : (index + (event.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length;
        buttons[next].focus();
      });
    });
  });
}

export function initSpotlightCards(root = document) {
  const preference = matchMedia("(prefers-reduced-motion: reduce)");
  root.querySelectorAll("[data-spotlight]").forEach((card) => {
    card.addEventListener("pointermove", (event) => {
      if (preference.matches || event.pointerType === "touch") return;
      const box = card.getBoundingClientRect();
      card.style.setProperty("--spot-x", `${event.clientX - box.left}px`);
      card.style.setProperty("--spot-y", `${event.clientY - box.top}px`);
    });
    card.addEventListener("pointerleave", () => {
      card.style.removeProperty("--spot-x"); card.style.removeProperty("--spot-y");
    });
  });
}
