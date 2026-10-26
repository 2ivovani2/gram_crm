---
version: alpha
colors:
  ink: "#070908"
  surface: "#111411"
  paper: "#F0EEE4"
  primary: "#DDF45B"
  info: "#55CFE8"
typography:
  body:
    fontFamily: "Onest, sans-serif"
  display:
    fontFamily: "Manrope, sans-serif"
rounded:
  card: "20px"
  control: "12px"
spacing:
  rhythm: "8px"
  section: "32px"
---

# Gramly product design

Gramly helps a channel owner welcome a new Telegram participant. Every screen should make the next useful action obvious and keep the actual Telegram message visible.

## Visual system

- Ink `#070908` is the primary canvas, graphite `#111411` the surface, paper `#F0EEE4` the foreground and lime `#DDF45B` the product accent.
- Cyan `#55CFE8` is reserved for information and connection states. Mint means success and coral means an error or destructive action.
- Onest is the interface face and Manrope the compact display face. Use large headings, short measures, thin rules and generous empty space.
- Cubigator is the guide. Use the approved mascot asset at useful sizes; do not add text inside mascot artwork.
- Real Telegram messages and controls explain the product better than abstract diagrams.

## Components and motion

- Mini App uses Lumen React primitives for buttons, forms, cards, status, feedback and overlays. Business components such as the chain editor and Telegram preview remain Gramly components.
- Public marketing pages use the same tokens but custom markup. Lumen must not turn the landing into a generic component gallery.
- Motion explains state changes. The landing's signature is a lime signal travelling from a join request to a personalised delivered message.
- Respect `prefers-reduced-motion`; no interaction depends on animation.

## Accessibility

- Interactive controls have visible focus, a 44 px minimum touch target and a textual accessible name.
- Status is expressed by text as well as colour. Dialogs trap focus and return it to their trigger.
- Layouts must work at 390, 430 and 1440 px and with long Russian copy.

## October 2026 refresh

The landing uses the approved animated Crocosaurus mascot, a strong typographic opening and distinct product accents: lime for Hello, cyan for View. Working interfaces use opaque surfaces and restrained 160–240 ms feedback. Admin and Mini App styles are scoped separately; shared palette tokens live in `frontend/welcome/src/gramly-theme.css`.

The Mini App follows Telegram's theme, including theme changes while open. Graphs use bars for daily volume, stacked bars for outcomes and lines with thresholds for technical latency. Different units have separate scales. The five activation steps describe current owner status, not measured conversion.

## Component and token ownership

The runtime palette remains canonical in `frontend/welcome/src/gramly-theme.css`; product CSS aliases consume these variables. Marketing uses the existing public token stylesheet. Onest owns interface text and Manrope owns headings. The refresh changes composition and spacing rather than the palette. Admin uses a compact grouped rail and quieter workspace panels; Mini App uses an inset five-destination navigation dock and a connected activation rail. Public pages retain the illustrated join-to-greeting scene.

21st supplies two inspected patterns: Klyv Animated Beam for measured landing connectors, and Badge Tabs (catalog item7885) for the moving active indicator. Their adaptations use existing GSAP/CSS/React; no animation dependency is added. Motion lasts160–240ms for interaction feedback, pauses off-screen for the public scene, and becomes static under reduced motion. Source provenance is retained with the adapted component.
