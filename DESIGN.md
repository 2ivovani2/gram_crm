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
  landingDisplay:
    fontFamily: "Unbounded, sans-serif"
  landingBody:
    fontFamily: "IBM Plex Sans, sans-serif"
  landingUtility:
    fontFamily: "IBM Plex Mono, monospace"
rounded:
  card: "20px"
  control: "12px"
spacing:
  rhythm: "8px"
  section: "32px"
---

# Gramly product design

## Public landing · 29 November 2026

The landing keeps the typography, colors and Crocosaurus motion of the Framer design approved on 8 November 2026 in project PSuId8RI9ElWjDB9FWlS. This section supersedes older public landing compositions below.

The public page restores full Hello and View chapters, a Hello capability list, setup steps, current server-owned tariff offers with an unavailable-price fallback, all 14 original Academy lessons, native FAQ and both launch actions. No Partners product promotion. Preserve the current typography, grid scenes and two Crocosaurus placements. Legal links remain in the footer. Academy reuses original lesson selection/retry behavior with no autoplay or business API calls.

Marketing tokens are scoped to `.gramly-home` in `frontend/styles/landing.css`: paper `#F3F4EE`, ink `#202720`, text `#596159`, line `#CAD0C5`, focus violet `#59349B`, Hello `#305536`, lime `#C4EC63`. Unbounded owns the wordmark and product names, IBM Plex Sans owns body/headings, and IBM Plex Mono owns navigation and captions. These OFL fonts are served locally with the original licenses in `frontend/assets/landing`; app Onest/Manrope tokens remain unchanged.

Technical grids, a two-color pixel signature, thin outlines and 2–4 px corners follow the approved Supabase Select reference. Original Crocosaurus vector animations are served locally through the existing Lottie player, with an image fallback. Existing GSAP supplies reveal/parallax, while native anchors and details provide navigation and FAQ. Animation pauses off-screen, in hidden tabs and on request; reduced motion disables continuous animation and parallax. Content remains available without JavaScript. No demo sends messages, calls business APIs or simulates financial success.

Gramly helps a channel owner welcome a new Telegram participant. Every screen should make the next useful action obvious and keep the actual Telegram message visible.

## Visual system

- Ink `#070908`, graphite `#111411`, paper `#F0EEE4` and lime `#DDF45B` form the shared palette. Marketing and Hello-admin use a paper workspace with dark brand chrome; the Mini App follows Telegram’s live light/dark theme.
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

Circles analytics (20 November 2026) retains paper/ink/lime/cyan and Manrope/Onest. Compact section tabs, grouped actions and divided rows adapt the retrieved 21st Financial Dashboard composition to existing Lumen/Gramly owners. The retrieved 21st Chart Component supplies the responsive Recharts container; charts load only on analytics navigation. Coverage is visible status, never a decorative score. Chart primary aliases `--control-acid`; secondary aliases `--cyan`. Financial totals are not animated. Provenance and license boundaries: docs/implementation/circles-analytics-20261120.md.

- Interactive controls have visible focus, a 44 px minimum touch target and a textual accessible name.
- Status is expressed by text as well as colour. Dialogs trap focus and return it to their trigger.
- Layouts must work at 390, 430 and 1440 px and with long Russian copy.

## October 2026 refresh

The landing uses the approved Cubigator mascot, a strong typographic opening and distinct product accents: lime for Hello, cyan for View. Working interfaces use opaque surfaces and restrained 160–240 ms feedback. Admin and Mini App styles are scoped separately; shared palette tokens live in `frontend/welcome/src/gramly-theme.css`.

The Mini App follows Telegram's theme, including theme changes while open. Graphs use bars for daily volume, stacked bars for outcomes and lines with thresholds for technical latency. Different units have separate scales. The five activation steps describe current owner status, not measured conversion.

## Component and token ownership

The runtime palette remains canonical in `frontend/welcome/src/gramly-theme.css`; product CSS aliases consume these variables. Marketing uses the existing public token stylesheet. Onest owns interface text and Manrope owns headings. The refresh changes composition and spacing rather than the palette. Admin uses a compact grouped rail and quieter workspace panels; Mini App uses an inset five-destination navigation dock and a connected activation rail. Public pages retain the illustrated join-to-greeting scene.

21st supplies two inspected patterns: Klyv Animated Beam for measured landing connectors, and Badge Tabs (catalog item7885) for the moving active indicator. Their adaptations use existing GSAP/CSS/React; no animation dependency is added. Motion lasts160–240ms for interaction feedback, pauses off-screen for the public scene, and becomes static under reduced motion. Source provenance is retained with the adapted component.

## Full component refresh

The public landing now opens on paper with a floating dark navigation bar, a centred headline and a wide interactive Hello/View workbench. Its reusable Action, Message and Report templates feed an asymmetric product bento, a dark sticky workflow timeline, period-aware pricing, an Academy shelf, a numbered accordion and the final product call to action. The mascot is a supporting guide instead of occupying the whole product demonstration.

Hello-admin uses a light semantic adapter in `admin-studio.css`: paper canvas, white panels, ink text and a dark collapsible rail. `admin-ui.tsx` owns Shell, PageHeader, MetricCard, SectionPanel, DataToolbar, Status and Segmented. Palette roles adapt for readable light-theme information/success/error states. Existing API, permission, paging and financial confirmation behavior remains canonical.

The Mini App workspace is1120px maximum on desktop and fluid on mobile. `miniapp-workspace.tsx` owns HomeOverview, PageIntro, SetupJourney, MessageSnapshot, MetricCard, ActionTile, DetailStrip, MotionGroup, AnimatedNumber and EditorStageRail. The new compositions reach greeting/editor, audience, broadcasts, subscription, learning and settings as well as home. Numeric animation is limited to nonfinancial metrics; assistive technology receives the exact final value immediately.

Motion sources inspected through21st include Animated Beam, Bento/Spotlight, Timeline, Interactive Hover Button, Badge Tabs, Sidebar, Blur Fade, Number Ticker and Animated List. They are adapted to existing GSAP/CSS/React, with no new animation dependencies. All real list content is immediately accessible; motion never gates data or actions. Reduced motion, off-screen/hidden-tab pause, keyboard focus and stable state geometry are required.

## Mascot and product composition · 27 October 2026

The current landing uses the existing `brand/cubigator-wave.png` in exactly two reserved square placements. Both images render on the server and retain their proportions at every breakpoint. The previous Crocosaurus Lottie layer has been removed; mascot rendering does not depend on JavaScript or motion.

Hello and View have separate full-width chapters: Hello pairs the chain sample with an interactive message; View pairs its data explanation with a report. The established join-to-message beam joins the product story to the workflow. Pricing, all14 Academy lessons, balance terms and FAQ keep their behavior. The final scene offers distinct Hello and View actions. Existing paper/ink/lime/cyan, Manrope/Onest and server rendering remain canonical.

Hero fan and Trigger to Action sources/provenance are retained in `docs/implementation/mascot-landing-20261027/`. Existing GSAP/CSS and WorkspaceIcon replace extra upstream dependencies. ScenarioRecipe owns only the When/Then presentation; scenario APIs, editor, event processing and delivery keep their existing owners.


## Owner bot copy · 28 October 2026

Use the existing Telegram-native premium icon set with one semantic heading icon, bold title and amounts, short paragraphs, and expanded blockquotes for conditions/instructions. Keep alert popups short plain text. Use icon_custom_emoji_id for inline buttons and the sole native channel-picker exception, with a readable fallback. Financial receipts are durable; intermediate screens and temporary statuses are not a chat transcript. See the owner message catalogue and UX-CONTRACT.md.

## GramlyPartners · 2 November 2026

Partners is a separate partner cabinet with isolated real and test ledgers. The approved direction is reference-led: a prominent balance and payout action, a large period chart and minimal forms. A compact today strip precedes the graph; bot/date filters open an explicit Apply/Cancel dialog. Sales, bots and payout history use quiet rows. Preserve exact cents, no-data states, draft input, revision conflicts and request idempotency.

Product-only violet tokens live in `frontend/welcome/src/partners/brand.css`: violet `#7c3aed`, its light-theme accessible variant `#6d28d9`, soft `#ede9fe` and ink `#171223`. Mini App semantic roles follow Telegram's live light/dark theme. Cubigator supports the greeting without displacing the balance. Always identify test versus real money; never combine the two ledgers. No new frontend dependency is introduced.

Hello-admin retains its existing light Shell, PageHeader, MetricCard and SectionPanel. Partners owns scoped adapters to the shell's public Lumen roles; its failure must leave Hello navigation usable. The landing demonstrates real product workflows with explicitly illustrative figures and no invented sales or customer proof. Hello, View and all fourteen lessons remain intact.

21st public catalog pages and previews informed the composition: Balance Chart (`@ssychui`), Finance Bento (`@romanvasnev`) and Financial Dashboard (`@ravikatiyar162`). Catalog code was not installed and project source was not submitted to generation services. Existing Lumen and project components implement the result. Local 21st review, responsive screenshots and independent review provide design QA; staging and real Telegram remain release gates.


## Living ecosystem · 4 November 2026

The public opening presents Hello, Partners and View together, ordered by welcoming readers, developing bots and understanding results. A shared product workbench demonstrates one user-driven action per product: personalise a greeting, change a cabinet view, choose a report period. Examples are explicitly labelled and never send messages, accept payments or call production APIs. The compact design at 390/430px keeps all three product choices readable before the demonstration; it is not a scaled desktop screenshot. Cubigator, Onest/Manrope, lessons, existing prices and the Telegram entry points remain canonical.

Stageshow's `static-card`, craft and framing references informed the hierarchy, realistic controls and responsive composition; existing semantic Django templates implement the demonstration. The inspected 21st table-12 reference informs the shared search/status/date toolbar and pagination. Existing 21st-adapted admin Shell/Status/Panel and Lumen controls remain the runtime owners. No kit, extra UI library or generation service is installed.

Hello-admin uses grouped navigation and URL-owned section, list filter, page and owner/invoice detail state. Partners groups operations, content and settings, with a persistent real/test selector. Staff checkboxes and role badges are removed. All valid Hello-admin SSO administrators have equal Partners business capabilities; authentication, private proxy proof, origin checks, financial confirmation, audit and owner isolation remain mandatory. Existing member records and audit history are preserved outside the user interface.
