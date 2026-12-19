# Plan wdrożenia ujednoliconego systemu UI i wytycznych Arondir

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ujednolicić wszystkie widoki HTML Arondira oraz alerty e-mail do jednego spójnego systemu UI wzorowanego na Reviews, z jednym źródłem prawdy (`arondir/ui.py` + `arondir/ui.css`), 4 spójnymi krajobrazami SVG, dokumentacją wytycznych i testami spójności.

**Architecture:** Wydzielamy wspólny moduł `arondir/ui.py` (słownik `PALETTE`, loader `ui.css`, 4 krajobrazy `landscape-*.svg`, rejestr ikon SVG, wspólny shell `render_page` oraz helpery komponentów) i jeden arkusz `arondir/ui.css` wstrzykiwany inline w `<style>`. Wszystkie widoki w `dashboard.py`, `dashboard_autoresearch.py`, `dashboard_reviews.py`, `web.py` oraz e-maile w `email_template.py` korzystają z tego jednego źródła prawdy, zbudowanego na jednoserwerowej architekturze ASGI z PR #17 (`afdf089`).

**Tech Stack:** Python 3.11+, Starlette/Uvicorn, czysty HTML5 + CSS3 (CSS custom properties, `:has()`, grid/flex, inline SVG), pytest + Starlette `TestClient`, headless Chromium do weryfikacji wizualnej.

**Spec:** `docs/superpowers/specs/2026-12-19-unified-ui-system-design.md`

## Global Constraints

- Zero JavaScriptu, zero nowych zależności runtime, zero zewnętrznych plików CSS lub fontów (zachowujemy `STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"` oraz `FORM_CSP_HEADER` z `form-action 'self'` tam gdzie był; `/oauth/consent` nie może mieć `form-action 'self'`).
- Jeden blok `<style>` z `arondir/ui.css` na każdej stronie HTML; zero per-page doklejek `<style>` i zero starych kolorów pergaminowych (`#f4f4ed`, `#fffefa`, `#e9e2d2`, `#faf5e8`).
- `pyproject.toml` `[tool.setuptools.package-data]` musi zawierać `logo.png`, `ui.css` i `landscape-*.svg`.
- Zachowanie istniejących kontraktów testowych: `<span class="pill attention">Attention</span>`, `<details class="diag-box" ...><summary>...</summary><pre class="diag">`, `<details class="exp-diag"><summary>Output</summary><pre>...</pre></details>`, `<meta http-equiv="refresh" content="5|15">`, `aria-current="page"`, `>{endpoint}</code>`, pola formularzy Reviews/Autoresearch/OAuth/MCP.
- Dokumentacja i komunikacja po polsku; etykiety UI w aplikacji pozostają po angielsku jak w reszcie Arondira.

## Review Focus

1. **Brak przycisku `Log out` lub rozjazd linków nawigacji między stronami**: gdy `admin_password` jest ustawiony, każda uwierzytelniona strona (`/`, `/runs/{id}`, `/reviews`, `/autoresearch`, `/autoresearch/{id}`, `/mcp/sessions`, `/oauth/consent`) musi wyświetlać identyczny zestaw zakładek i przycisk `Log out`, natomiast `/login` nie może ujawniać zakładek ani przycisku `Log out`.
2. **Kolizje ID w `<defs>` plików SVG krajobrazów lub wygaszanie tła innym kolorem niż `--bg`**: każdy `landscape-*.svg` musi mieć prefiksowane ID w `<defs>`, `viewBox="0 0 420 133"`, `aria-hidden="true"` i gradient z koloru `#f6f8f5` do przezroczystości.
3. **Niezgodność tokenów `PALETTE` z `ui.css` albo z e-mailem/sparklinem**: test automatyczny weryfikuje, że każdy kolor z `PALETTE` odpowiada zmiennej CSS w `arondir/ui.css` oraz że `email_template.render_alert` i sparkline korzystają wyłącznie z `PALETTE`.
4. **Długie nazwy repozytoriów, tytuły PR i komunikaty błędów na mobile (`390px`)**: brak poziomego overflow, zawijanie długich tokenów/ID (`overflow-wrap: anywhere`), czytelne zachowanie nagłówka i przycisków na wąskim ekranie.
5. **Escaping niezaufanych danych z GitHub/workera w nowych helperach UI**: `page_heading`, `section_heading`, `status_pill` i `render_page` muszą bezpiecznie escapować napisy tekstowe i atrybuty, przy wyraźnym rozdzieleniu parametrów plain-text od pre-escapowanego HTML.

---

### Task 1: Rdzeń systemu UI (`arondir/ui.py`, `arondir/ui.css`, 4 krajobrazy SVG, `pyproject.toml`)

**Files:**
- Create: `arondir/ui.py`
- Create: `arondir/ui.css`
- Create: `arondir/landscape-activity.svg`
- Create: `arondir/landscape-reviews.svg`
- Create: `arondir/landscape-autoresearch.svg`
- Create: `arondir/landscape-mcp.svg`
- Delete: `arondir/reviews.css` (po migracji Reviews w Task 2 — lub usunąć w Task 2)
- Delete: `arondir/review-landscape.svg` (po migracji Reviews w Task 2)
- Modify: `pyproject.toml:20-22`
- Test: `tests/test_ui_consistency.py`

**Interfaces:**
- Produces in `arondir/ui.py`:
  - `PALETTE: dict[str, str]` (klucze ze specyfikacji: `bg`, `paper`, `surface_subtle`, `ink`, `quiet`, `rule`, `rule_strong`, `pine`, `pine_hover`, `pine_border`, `mint`, `mint_soft`, `header_bg`, `header_ink`, `header_nav`, `accent_gold`, `focus`, `ok_bg`, `ok_fg`, `info_bg`, `info_fg`, `warn_bg`, `warn_fg`, `danger_bg`, `danger_fg`, `muted_bg`, `muted_fg`)
  - `STYLE: str` (zawartość `arondir/ui.css`)
  - `LANDSCAPES: dict[str, str]` (klucze: `"activity"`, `"reviews"`, `"autoresearch"`, `"mcp"`)
  - `escape(value: object) -> str`
  - `icon(name: str, *, cls: str = "ui-icon") -> str`
  - `count_badge(number: int) -> str`
  - `status_pill(label: str, variant: str = "", *, icon_name: str | None = None) -> str`
  - `page_heading(title: str, *, landscape: str | None = None, meta_html: str = "", back: tuple[str, str] | None = None) -> str`
  - `section_heading(title: str, *, count: int | None = None, action_html: str = "") -> str`
  - `render_page(title: str, body_html: str, *, nav_links: Sequence[tuple[str, str]] | None = None, active_href: str | None = None, refresh_seconds: int = 0, show_logout: bool = False, main_class: str = "") -> str`

- [ ] **Step 1: Napisać testy jednostkowe dla rdzenia UI w `tests/test_ui_consistency.py`**
  - Testy:
    - `test_palette_matches_ui_css_tokens()`: dla każdego klucza w `PALETTE` odpowiadająca zmienna CSS (`--` + klucz z `_` -> `-`) istnieje w `arondir/ui.css` i ma tę samą wartość (case-insensitive).
    - `test_landscapes_share_canvas_fade_and_unique_ids()`: wszystkie 4 krajobrazy (`activity`, `reviews`, `autoresearch`, `mcp`) mają `viewBox="0 0 420 133"`, `class="ui-landscape"`, `aria-hidden="true"`, `#f6f8f5` fade oraz unikalne ID w `<defs>` między plikami.
    - `test_render_page_shell_nav_active_logout_and_escaping()`: sprawdza `<style>{ui.STYLE}</style>`, `class="active" aria-current="page"` na aktywnym linku, obecność/brak formularza `/logout`, escapowanie `<script>` w `title` i `back`.
- [ ] **Step 2: Uruchomić testy i potwierdzić FAIL (brak modułu `arondir.ui`)**
  - Run: `uv run pytest tests/test_ui_consistency.py -v`
- [ ] **Step 3: Utworzyć 4 pliki `arondir/landscape-*.svg`, `arondir/ui.css`, `arondir/ui.py` i zaktualizować `pyproject.toml`**
  - `landscape-reviews.svg`: oryginalna grafika z `review-landscape.svg` z klasą `ui-landscape` i prefiksowanymi ID (`rev-*`).
  - `landscape-activity.svg`, `landscape-autoresearch.svg`, `landscape-mcp.svg`: 3 spójne krajobrazy `420×133` w identycznej palecie i wygaszaniu `#f6f8f5`, z prefiksowanymi ID (`act-*`, `ar-*`, `mcp-*`).
  - `arondir/ui.css`: kompletny, czysty, responsywny arkusz oparty na `reviews.css` i tokenach `:root` dla wszystkich komponentów (header, nav, logout, heading, landscape, section head, count, card, stats, row, mark, timeline, pills, forms, `.ui-choice`, buttons, banners, tables, `.diag-box`/`.diag`/`.exp-diag`, auth centered card, reviews approval controls, empty states, breakpointy `900/820/680/410px`).
  - `arondir/ui.py`: implementacja publicznego API i rejestru ikon SVG.
  - `pyproject.toml`: dodać `ui.css` i `landscape-*.svg` do `package-data`.
- [ ] **Step 4: Uruchomić testy i potwierdzić PASS**
  - Run: `uv run pytest tests/test_ui_consistency.py -v`
- [ ] **Step 5: Commit**

---

### Task 2: Migracja Reviews (`arondir/dashboard_reviews.py`) i usunięcie starych plików `reviews.css` / `review-landscape.svg`

**Files:**
- Modify: `arondir/dashboard_reviews.py`
- Modify: `arondir/web.py` (tymczasowo / docelowo — w Task 4 pełna migracja `web.py`, w Task 2 przełączenie `dashboard_reviews.STYLE = ui.STYLE`)
- Delete: `arondir/reviews.css`
- Delete: `arondir/review-landscape.svg`
- Modify: `pyproject.toml` (usunięcie starych wpisów `reviews.css`, `review-landscape.svg`)
- Test: `tests/test_dashboard_reviews.py`

**Interfaces:**
- Consumes: `arondir.ui` (`STYLE`, `escape`, `icon`, `count_badge`, `page_heading`, `section_heading`)
- Produces: niezmienione publiczne `dashboard_reviews.render(...)`, `dashboard_reviews.enqueue(...)`, `dashboard_reviews.STYLE`

- [ ] **Step 1: Przepiąć `arondir/dashboard_reviews.py` na `arondir.ui`**
  - Zastąpić lokalny `_ICONS`/`_icon`/`_LANDSCAPE`/`_count` wywołaniami z `arondir.ui`.
  - Użyć wspólnych klas `.ui-card`, `.ui-row`, `.ui-mark`, `.ui-title`, `.ui-meta`, `.ui-empty`, `.ui-count`, `.ui-refresh`, `.ui-btn-text`, `.ui-btn-primary`, `.ui-choice`, `.pill`, zachowując wszystkie nazwy/wartości pól formularzy i estetykę Reviews 1:1.
  - Usunąć `arondir/reviews.css` i `arondir/review-landscape.svg`, zaktualizować `pyproject.toml`.
- [ ] **Step 2: Uruchomić testy Reviews**
  - Run: `uv run pytest tests/test_dashboard_reviews.py -v`
- [ ] **Step 3: Commit**

---

### Task 3: Migracja Activity, Run timeline i Autoresearch (`arondir/dashboard.py`, `arondir/dashboard_autoresearch.py`)

**Files:**
- Modify: `arondir/dashboard.py`
- Modify: `arondir/dashboard_autoresearch.py`
- Test: `tests/test_dashboard.py`

**Interfaces:**
- Consumes: `arondir.ui` (`PALETTE`, `STYLE`, `escape`, `icon`, `count_badge`, `page_heading`, `section_heading`, `render_page`)
- Produces:
  - `dashboard.STYLE = ui.STYLE`
  - `dashboard.render(logs, route, *, autoresearch_nav=False, nav_links=None, show_logout=False)`
  - `DashboardApp(..., nav_links=None, show_logout: bool = False)`

- [ ] **Step 1: Zrefaktoryzować `arondir/dashboard.py`**
  - Usunąć inline `STYLE` (zostawić alias `STYLE = ui.STYLE`) i zastąpić `_page_shell(...)` delegacją do `ui.render_page(...)` z obsługą `show_logout` i `active_href` (`"/"` / `"/autoresearch"`).
  - Przebudować HTML w `render(...)`:
    - Activity (`/`): `ui.page_heading("Worker activity", landscape="activity", meta_html=...)`, 3 karty `.ui-stats` / `.ui-stat`, `ui.section_heading("Run history", count=len(runs), action_html=refresh_link)`, lista `.ui-card` z wierszami `.ui-row` + `.ui-mark` + `.pill` (zachowując dokładnie `<span class="pill attention">Attention</span>`).
    - Run timeline (`/runs/{run_id}`): `ui.page_heading("Run timeline", back=("/", "All runs"), meta_html=...)`, `ui.section_heading("Latest events", count=len(rows))`, `.ui-card.ui-timeline`.
- [ ] **Step 2: Zrefaktoryzować `arondir/dashboard_autoresearch.py`**
  - Zaktualizować `_build_sparkline_svg` na kolory z `ui.PALETTE` (`rule`, `pine`, `ok_fg`, `focus`, `danger_fg`, `quiet`).
  - `_render_autoresearch_list`: `ui.page_heading("Autoresearch", landscape="autoresearch", meta_html=...)`, `.ui-stats`, `ui.section_heading("Jobs", count=len(jobs), action_html=refresh_link)`, lista w `.ui-card` z `.ui-row` + `.ui-mark` + `.pill`, sekcja `New Autoresearch Job` w `.ui-card.ui-card-pad` z ujednoliconymi polami formularza i przyciskiem `.ui-btn-primary`.
  - `_render_autoresearch_detail`: `ui.page_heading("Autoresearch job", back=("/autoresearch", "All autoresearch jobs"), meta_html=...)` (bez ilustracji), `.ui-stats`, sekcje `Summary`, `Diagnostics` (zachowując dokładne znaczniki `.diag-box` i `.exp-diag` z testów!), `Metric trend`, `Experiments`.
  - `_render_error_page`: `ui.page_heading(f"Request error ({status})", back=(back_href, back_label))` + `.banner.error`.
- [ ] **Step 3: Uruchomić testy dashboardu**
  - Run: `uv run pytest tests/test_dashboard.py -v`
- [ ] **Step 4: Commit**

---

### Task 4: Migracja `arondir/web.py` (Reviews, MCP Sessions, OAuth Consent, Sign in, błędy)

**Files:**
- Modify: `arondir/web.py`
- Test: `tests/test_web.py`, `tests/test_dashboard_reviews.py`

**Interfaces:**
- Consumes: `arondir.ui` (`render_page`, `page_heading`, `section_heading`, `icon`, `count_badge`, `escape`)

- [ ] **Step 1: Usunąć `_EXTRA_STYLE` i zduplikowanego shella z `arondir/web.py`**
  - Zastąpić `_html_page(...)` cienkim wrapperem na `ui.render_page(...)` z jednolitym `nav_links`, `active_href` i `show_logout=admin_enabled and authenticated` (na `/login` przy `authenticated=False` przekazać `nav_links=None`, `show_logout=False`, `main_class="ui-main-narrow"`).
  - Przekazać `show_logout=admin_secret is not None` do `DashboardApp(...)` w `create_app(...)`.
- [ ] **Step 2: Przepisać widoki w `arondir/web.py` na wspólne komponenty UI**
  - `/login`: `ui.page_heading("Sign in")` + `.ui-card.ui-card-pad` + `.field` + `.ui-btn-primary`.
  - `/mcp/sessions`: `ui.page_heading("MCP Sessions", landscape="mcp", meta_html=...)`, bannery, `Connect an MCP client` w `.ui-card.ui-card-pad.connect` (z zachowaniem `>{endpoint}</code>`), `Static token for clients without OAuth` w `.ui-card.ui-card-pad` z kartami `.ui-choice` (`:has(:checked)`), `ui.section_heading("Active & revoked sessions", count=len(sessions))` i lista w `.ui-card` z `.ui-row` + `.ui-mark` + `.pill` + `.ui-btn-text.ui-btn-danger-text`.
  - `/oauth/consent`: `ui.page_heading("Authorize MCP Client", meta_html=...)` (bez ilustracji), `.ui-card.ui-card-pad`, `.ui-choice` dla scopes/repos, przyciski `.ui-btn-primary` + `.ui-btn-secondary`.
  - Strony błędów OAuth/CSRF: `ui.page_heading(...)` + `.banner.error`.
- [ ] **Step 3: Uruchomić testy `test_web.py` i `test_dashboard_reviews.py`**
  - Run: `uv run pytest tests/test_web.py tests/test_dashboard_reviews.py -v`
- [ ] **Step 4: Commit**

---

### Task 5: Ujednolicenie alertów e-mail (`arondir/email_template.py`) i aktualizacja `tests/test_telemetry.py`

**Files:**
- Modify: `arondir/email_template.py`
- Modify: `tests/test_telemetry.py:173-176`
- Test: `tests/test_telemetry.py`, `tests/test_ui_consistency.py`

**Interfaces:**
- Consumes: `arondir.ui.PALETTE`

- [ ] **Step 1: Zaktualizować `arondir/email_template.py`**
  - Zaimportować `PALETTE` z `.ui`.
  - Zastąpić starą paletę pergaminową (`#e9e2d2`, `#faf5e8`, `#d8c9a6`, `#302c22`, `#233f34`, `#25533f`, `#82591e`, `#863f32`) kolorami z `PALETTE` (`bg`, `paper`, `rule`, `ink`, `quiet`, `header_bg`, `header_ink`, `accent_gold`, `pine`, `warn_fg`, `danger_fg`, `surface_subtle`), zachowując tabelowy layout inline-styled dla klientów pocztowych i `cid:arondir-logo`.
- [ ] **Step 2: Zaktualizować asercję koloru w `tests/test_telemetry.py:174` na `PALETTE["pine"]` (`#196249`)**
- [ ] **Step 3: Uruchomić `tests/test_telemetry.py`**
  - Run: `uv run pytest tests/test_telemetry.py -v`
- [ ] **Step 4: Commit**

---

### Task 6: Dokumentacja wytycznych (`docs/ui-guidelines.md`, `AGENTS.md`, `CONTRIBUTING.md`) i pełny test spójności (`tests/test_ui_consistency.py`)

**Files:**
- Create: `docs/ui-guidelines.md`
- Create: `AGENTS.md`
- Modify: `CONTRIBUTING.md`
- Modify: `tests/test_ui_consistency.py`

- [ ] **Step 1: Rozbudować `tests/test_ui_consistency.py` o pełne testy end-to-end wszystkich tras i maili**
  - Test `test_all_web_routes_share_single_stylesheet_shell_and_logout`: sprawdza `/`, `/runs/{id}`, `/reviews`, `/autoresearch`, `/autoresearch/{id}`, `/mcp/sessions`, `/oauth/consent`, `/login`, oraz stronę błędu `/autoresearch/nonexistent`:
    - dokładnie 1 blok `<style>` identyczny z `arondir.ui.STYLE`,
    - brak starych kolorów pergaminowych (`#f4f4ed`, `#fffefa`, `#e9e2d2`, `#faf5e8`),
    - poprawny `aria-current="page"` na każdej z 4 głównych zakładek,
    - przycisk `Log out` obecny na każdej uwierzytelnionej trasie i nieobecny na `/login` (gdzie też nie ma linków chronionych zakładek),
    - 4 unikalne ilustracje SVG na głównych zakładkach i brak ilustracji na `/runs/{id}`, `/autoresearch/{id}`, `/oauth/consent`, `/login`.
  - Test `test_email_alert_uses_unified_palette_and_no_legacy_parchment`: weryfikuje wszystkie 3 warianty (`completed`, `blocked`, `failed`) w `email_template.render_alert(...)`.
- [ ] **Step 2: Napisać `docs/ui-guidelines.md` (po polsku) i `AGENTS.md` (po polsku) oraz dodać wzmiankę w `CONTRIBUTING.md`**
- [ ] **Step 3: Uruchomić pełny zestaw testów**
  - Run: `uv run pytest -q`
- [ ] **Step 4: Commit**

---

### Task 7: Weryfikacja wizualna wszystkich widoków (desktop + mobile + e-mail)

**Files:**
- Tymczasowy skrypt zrzutów w katalogu scratch (poza repo) — zero śmieci w repozytorium.

- [ ] **Step 1: Wyrenderować wszystkie widoki (Activity, Run timeline, Reviews, Autoresearch list + detail, MCP Sessions, OAuth Consent, Sign in, e-mail alert) w headless Chromium dla desktop (`1280×900`) i mobile (`390×844`)**
- [ ] **Step 2: Obejrzeć zrzuty przez `read_file`, sprawdzić asymetrie, wyrównania, kontrast, brak poziomego overflow i spójność 4 ilustracji SVG**
- [ ] **Step 3: Poprawić wszelkie wyłapane detale wizualne, powtórzyć zrzuty i pełny `uv run pytest -q`**
- [ ] **Step 4: Zacommitować ewentualne poprawki i zweryfikować czysty `git status`**
