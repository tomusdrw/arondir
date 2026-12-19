# Projekt ujednoliconego systemu UI i wytycznych Arondir

Data: 2026-12-19

## Intencja i uzasadnienie

Strona **Reviews** (`/reviews`) została zbudowana w nowszym, dopracowanym stylu botanicznym (`arondir/reviews.css` + `arondir/review-landscape.svg`), podczas gdy pozostałe widoki projektu korzystają ze starszej, niespójnej stylistyki rozbitej na dwa osobne shelle HTML (`dashboard._page_shell` i `web._html_page`), trzy nakładające się warstwy CSS (`dashboard.STYLE`, `web._EXTRA_STYLE`, `reviews.css`) oraz oddzielną, pergaminową paletę w alertach mailowych (`arondir/email_template.py`).

Celem projektu jest:
1. **Pełne ujednolicenie wizualne i architektoniczne** wszystkich widoków webowych oraz alertów e-mail do jednego spójnego systemu opartego na estetyce **Reviews**.
2. **Jedno źródło prawdy** dla layoutu, tokenów kolorów, komponentów i ikon — tak aby przyszłe zmiany stylu aplikowały się automatycznie w całym projekcie, a nie per podstrona.
3. **Spójna seria ilustracji w nagłówkach głównych zakładek** (zachowująca ilustrację z Reviews i dodająca 3 pokrewne ilustracje dla pozostałych głównych zakładek), ułatwiająca natychmiastową orientację, na której zakładce znajduje się użytkownik.
4. **Trwałe wytyczne projektowe (guidelines)** dla ludzi i agentów AI wraz z automatycznymi testami spójności, zapobiegającymi przyszłym rozjazdom UI.

## Cele, non-goals i anti-goals

### Cele

- Jeden wspólny moduł UI (`arondir/ui.py`) i jeden wspólny arkusz CSS (`arondir/ui.css`) obsługujące **wszystkie** widoki HTML:
  - Activity (`/`)
  - Run timeline (`/runs/{run_id}`)
  - Reviews (`/reviews`)
  - Autoresearch list (`/autoresearch`)
  - Autoresearch detail (`/autoresearch/{job_id}`)
  - MCP Sessions (`/mcp/sessions`)
  - OAuth Consent (`/oauth/consent`)
  - Sign in (`/login`)
  - Strony błędów (Autoresearch 4xx, OAuth/Sessions 400/403)
- Jeden wspólny słownik tokenów kolorystycznych (`arondir.ui.PALETTE`) używany przez `arondir/ui.css` (źródło kanoniczne), wykres sparkline SVG w `arondir/dashboard_autoresearch.py` oraz szablony e-mail w `arondir/email_template.py`.
- Spójna nawigacja na każdej podstronie: ten sam ciemnozielony pasek górny (`#113a31`), aktywna zakładka oznaczona zarówno wizualnie (złote podkreślenie `#e9bb71`), jak i semantycznie (`class="active" aria-current="page"`), oraz przycisk **Log out** obecny na każdej uwierzytelnionej podstronie (gdy włączone jest hasło administratora), także na `/` i `/autoresearch`.
- Seria 4 spójnych ilustracji SVG (`420×133`, identyczna paleta, identyczny gradient wygaszania `#f6f8f5` z lewej strony, ta sama estetyka warstwowego krajobrazu sosnowo-górskiego) dla 4 głównych zakładek:
  - `landscape-activity.svg` — Activity
  - `landscape-reviews.svg` — Reviews (niezmieniona grafika z obecnego `review-landscape.svg`)
  - `landscape-autoresearch.svg` — Autoresearch
  - `landscape-mcp.svg` — MCP Sessions
- Ujednolicenie palety alertów mailowych (`arondir/email_template.py`) z zachowaniem kompatybilności klientów pocztowych (layout tabelowy + style inline oparte na `PALETTE`).
- Dokumentacja wytycznych (`docs/ui-guidelines.md`), reguły dla agentów (`AGENTS.md` w katalogu głównym repo), wzmianka w `CONTRIBUTING.md` oraz zestaw testów regresji (`tests/test_ui_consistency.py`).
- Wizualna weryfikacja wszystkich głównych widoków i wersji mobilnej (render w przeglądarce + zrzuty ekranu) przed zakończeniem wdrożenia.

### Non-goals

- Dodawanie JavaScriptu, bundlerów (Vite/Tailwind/npm) lub silników szablonów (Jinja2).
- Zmiana logiki biznesowej, endpointów API JSON, polityki CSRF/Origin/Host, walidacji ścieżek w `_web_paths` (PR #17) czy nazw tras.
- Zmiana kierunku wizualnego względem obecnej strony Reviews (Reviews jest punktem wyjścia — dopracowanym spójnie w całym projekcie).

### Anti-goals

- Pozostawienie dwóch równoległych shelli HTML lub arkuszy CSS per podstrona.
- Osłabianie nagłówków CSP (`STRICT_CSP`, `FORM_CSP_HEADER`) — brak zewnętrznych fontów, brak skryptów, brak zewnętrznych plików CSS.
- Naruszenie kontraktów bezpieczeństwa (np. dodanie `form-action 'self'` na `/oauth/consent`, co zablokowałoby przekierowanie OAuth 303, albo brak escapingu danych z GitHub/workera).
- Przeładowanie podstron detali, formularza logowania lub zgody OAuth ciężkimi ilustracjami.

## Ograniczenia techniczne

1. **Content Security Policy (CSP)**:
   - Dashboard / Autoresearch / OAuth Consent używają `STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'"`.
   - Reviews / Sign in / MCP Sessions używają `FORM_CSP_HEADER` (dodatkowo `form-action 'self'`).
   - Konsekwencja: cały CSS musi być wstrzykiwany inline w `<style>`, a ikony i krajobrazy muszą być inline `<svg>` (zero zewnętrznych assetów CSS/JS i brak `data:` URI).
2. **Dystrybucja pakietu (`pyproject.toml`)**:
   - `[tool.setuptools.package-data]` dla `arondir` musi obejmować `logo.png`, `ui.css` oraz wszystkie `landscape-*.svg` (i usunąć nieużywane `reviews.css` / `review-landscape.svg`).
3. **Kontrakty istniejących testów**:
   - `tests/test_dashboard.py`:
     - dokładny ciąg `STRICT_CSP`,
     - `<span class="pill attention">Attention</span>` na `/`,
     - `<meta http-equiv="refresh" content="5">` oraz `15` w Autoresearch,
     - struktura diagnostyki `<details class="diag-box" ...><summary>...</summary><pre class="diag">` oraz `<details class="exp-diag"><summary>Output</summary><pre>...</pre></details>`.
   - `tests/test_dashboard_reviews.py`:
     - pola formularzy (`_csrf`, `action`, `id`, `repo`), `aria-current="page">Reviews`, `form-action 'self'`, `Cache-Control: no-store`.
   - `tests/test_web.py`:
     - `>{endpoint}</code>` w instrukcji połączenia MCP, brak `form-action 'self'` w `/oauth/consent`, działające formularze `/login`, `/logout`, `/oauth/consent`, `/mcp/sessions`.
   - `tests/test_telemetry.py:174`:
     - obecna asercja starego koloru `#25533f` dla ukończonego alertu Autoresearch zostanie zaktualizowana na `PALETTE["pine"]` (`#196249`).
4. **Kompatybilność wsteczna i integracja z PR #17**:
   - Po PR #17 (`afdf089`) oba punkty wejścia (`arondir.dashboard` i `arondir.web`) uruchamiają jedną aplikację ASGI (`create_app`), a Activity i Autoresearch idą przez wspólny `dashboard_endpoint`.
   - `dashboard.render(...)` oraz `DashboardApp` muszą nadal działać bezpośrednio w testach jednostkowych i przez `create_app`, przyjmując opcjonalne `show_logout: bool = False`.
   - `dashboard.STYLE` i `dashboard_reviews.STYLE` mogą pozostać cienkimi aliasami wskazującymi na `ui.STYLE` (na wypadek zewnętrznych importów), bez duplikacji zawartości.

## Rozważane podejścia

### Podejście A (wybrane): Wspólny moduł `arondir/ui.py` + `arondir/ui.css` + `PALETTE` + 4 spójne krajobrazy SVG

- **Opis**: Wydzielenie jednego modułu `arondir/ui.py` (shell strony, tokeny `PALETTE`, rejestr ikon SVG, helpery komponentów) i jednego arkusza `arondir/ui.css` (opartego na tokenach i estetyce `reviews.css`), przepięcie `dashboard.py`, `dashboard_autoresearch.py`, `dashboard_reviews.py`, `web.py` i `email_template.py` na to jedno źródło prawdy oraz dodanie `docs/ui-guidelines.md`, `AGENTS.md` i `tests/test_ui_consistency.py`.
- **Zalety**: Zero nowych zależności, pełna zgodność ze `STRICT_CSP`, natychmiastowa propagacja każdej zmiany stylu w całym projekcie, brak duplikacji shella i CSS, łatwe testowanie spójności.
- **Kompromisy**: Wymaga jednorazowej refaktoryzacji znaczników HTML na pozostałych podstronach i ostrożnego zachowania asercji z obecnych testów.

### Podejście B (odrzucone): Zewnętrzny statyczny CSS (`/static/ui.css`) + silnik szablonów (Jinja2)

- **Opis**: Przeniesienie widoków do szablonów Jinja2 i serwowanie zewnętrznego pliku CSS.
- **Dlaczego odrzucone**: Wymaga dodania zależności runtime i rozluźnienia `STRICT_CSP` (`style-src 'self'`), łamie istniejące testy CSP i kłóci się z lekką architekturą bez zależności frontendowych.

### Podejście C (odrzucone): Doklejenie `reviews.css` do obu obecnych shelli

- **Opis**: Pozostawienie `dashboard._page_shell` i `web._html_page` i dołączenie `reviews.css` do obu.
- **Dlaczego odrzucone**: Utrwala dwa rozbieżne shelle, podwójne klasy komponentów (`.panel` / `.card` / `.rv-card`, `.pill` / `.rv-status`), brak przycisku `Log out` na części stron oraz nie eliminuje przyszłego dryfu stylów.

## Architektura systemu UI

### 1. Paleta i tokeny (`arondir/ui.py` + `arondir/ui.css`)

Kanoniczny zestaw tokenów kolorystycznych (wzorowany bezpośrednio na `reviews.css` + ciemnozielonym nagłówku aplikacji):

| Token CSS | Klucz `PALETTE` | Wartość | Rola |
|---|---|---|---|
| `--bg` | `bg` | `#f6f8f5` | Tło strony (i tło zewnętrzne maila) |
| `--paper` | `paper` | `#ffffff` | Powierzchnia kart i formularzy |
| `--surface-subtle` | `surface_subtle` | `#f8faf8` | Subtelne podświetlenie hover/accordion/tło kodu |
| `--ink` | `ink` | `#173a30` | Główny tekst |
| `--quiet` | `quiet` | `#587067` | Tekst drugorzędny, etykiety, metadane |
| `--rule` | `rule` | `#dce5de` | Standardowe obramowania kart i separatorów |
| `--rule-strong` | `rule_strong` | `#d4dfd6` | Separator nagłówka strony i pól wejściowych |
| `--pine` | `pine` | `#196249` | Główny kolor akcentu, linki, CTA |
| `--pine-hover` | `pine_hover` | `#104c38` | Hover głównego przycisku |
| `--pine-border` | `pine_border` | `#175941` | Obramowanie głównego przycisku |
| `--mint` | `mint` | `#eff8f2` | Tło zaznaczonej opcji / sukcesu |
| `--mint-soft` | `mint_soft` | `#edf4ef` | Tło kafelka ikony (`.ui-mark`) |
| `--header-bg` | `header_bg` | `#113a31` | Pasek górny (web i e-mail) |
| `--header-ink` | `header_ink` | `#fff9e9` | Kolor marki w pasku górnym |
| `--header-nav` | `header_nav` | `#c9dcd4` | Nieaktywne linki nawigacji |
| `--accent-gold` | `accent_gold` | `#e9bb71` | Aktywna zakładka i akcent nagłówka |
| `--focus` | `focus` | `#c08026` | Pierścień focus (`outline: 3px solid var(--focus)`) |
| `--ok-bg` / `--ok-fg` | `ok_bg` / `ok_fg` | `#eaf5ee` / `#245d45` | Status pozytywny (Finished, Watching, Active, Keep) |
| `--info-bg` / `--info-fg` | `info_bg` / `info_fg` | `#e8f1ff` / `#295e9a` | Status w toku (Reviewing, Researching, Queued, Open) |
| `--warn-bg` / `--warn-fg` | `warn_bg` / `warn_fg` | `#fff3da` / `#85520b` | Ostrzeżenie / oczekiwanie (Delayed, Blocked decision) |
| `--danger-bg` / `--danger-fg` | `danger_bg` / `danger_fg` | `#fbe8e0` / `#983b26` | Błąd / uwaga / destrukcyjne akcje (Attention, Failed, Blocked, Revoked) |
| `--muted-bg` / `--muted-fg` | `muted_bg` / `muted_fg` | `#e8efe9` / `#446458` | Neutralne etykiety i liczniki (`.ui-count`, Cancelled) |

Typografia i geometria (identyczne jak na Reviews):
- Treść: `14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif`.
- Nagłówek `h1` i nazwa marki `.brand`: `Georgia, serif` (`h1`: `41px` desktop / `36px` tablet, `line-height: 1.15`, `letter-spacing: -1.6px`).
- Nagłówki sekcji `h2`: `17px`, `font-weight: 650`, `letter-spacing: -0.3px`, flex z licznikiem `.ui-count` i opcjonalnym linkiem po prawej.
- Karty `.ui-card`: `background: var(--paper); border: 1px solid var(--rule); border-radius: 14px; box-shadow: 0 2px 4px #16392f05, 0 1px 1px #16392f04;`.
- Breakpointy responsywne: `900px` (pasek górny), `820px` (tablet), `680px` (mobile), `410px` (wąski mobile).

### 2. Jeden shell strony (`arondir.ui.render_page`)

`render_page(...)` zastępuje zarówno `dashboard._page_shell`, jak i `web._html_page`:
- Parametry: `title`, `body_html`, `nav_items` (lista par `(label, href, key)`), `active_nav`, `refresh_seconds`, `show_logout` (bool).
- Renderuje jeden arkusz `<style>{STYLE}</style>` na każdej stronie bez żadnych per-page doklejek.
- Aktywny element nawigacji zawsze dostaje `class="active" aria-current="page"`.
- Gdy `show_logout=True`, pasek górny zawsze zawiera formularz `POST /logout` z przyciskiem `Log out` — spójnie na Activity, Reviews, Autoresearch i MCP Sessions.
- Na `/login` (gdy `authenticated=False`) pasek nawigacji nie wyświetla linków chronionych zakładek (pokazuje czysty nagłówek marki Arondir).
- `DashboardApp` otrzymuje w `create_app` `nav_links` oraz `show_logout=admin_secret is not None`, dzięki czemu `dashboard_endpoint` (wprowadzony w PR #17) renderuje identyczną nawigację i przycisk `Log out` jak pozostałe endpointy w `web.py`.

### 3. Seria 4 spójnych krajobrazów SVG

Wszystkie 4 pliki mają identyczne parametry konstrukcyjne:
- `viewBox="0 0 420 133"`, `class="ui-landscape"`, `aria-hidden="true"`.
- Identyczny lewy gradient zanikania (`#f6f8f5` -> transparent, pasujący do `--bg`), unikający kolizji z tekstem tytułu po lewej.
- Identyczna paleta warstw (od najjaśniejszej `#dce8df` w tle po `#1d5143` na pierwszym planie + ciepłe słońce/akcent `#f3d9a2`).
- Unikalny, subtelny motyw rozróżniający zakładkę:
  1. `landscape-activity.svg` (**Activity**): sosnowa dolina z wijącym się strumieniem/szlakiem oraz sylwetką wieży obserwacyjnej / strażnicy nad rzeką.
  2. `landscape-reviews.svg` (**Reviews**): dokładna obecna grafika z `review-landscape.svg` (górskie szczyty, słońce, gaje sosnowe, ptaki).
  3. `landscape-autoresearch.svg` (**Autoresearch**): pasmo wzgórz z kopułą obserwatorium na grzbiecie oraz subtelnym łukiem punktów pomiarowych / gwiazd na niebie.
  4. `landscape-mcp.svg` (**MCP Sessions**): dolina z dwoma sosnowymi wzgórzami połączonymi kamiennym łukowym mostem i subtelnymi sygnałami łączności.
- Każdy plik SVG używa prefiksowanych lokalnych ID w `<defs>` (np. `fade-act`, `pine-act`), żeby nie kolidowały w DOM.

### 4. Mapowanie widoków na wspólny system komponentów

1. **Activity (`/`)**:
   - `page_heading("Worker activity", landscape="activity", meta=[...])` (informacja o odświeżaniu + szybkie podsumowanie).
   - 3 karty statystyk (`ui-stats`: `Recent runs`, `Finished`, `Need attention`) w stylu `--paper` + delikatny cień + akcent górny (`--pine`, dla `Need attention` `--focus` / danger gdy > 0).
   - Sekcja `h2`: `Run history` + licznik `ui-count` + link `Refresh` z ikoną SVG.
   - Lista w `ui-card`: wiersze `.ui-row` z kafelkiem ikony `.ui-mark`, nazwą przebiegu, metadanymi z separatorami `·`, pigułką statusu (`.pill`, zachowując dokładny HTML `<span class="pill attention">Attention</span>` dla `Attention`) oraz czasem.
2. **Run timeline (`/runs/{run_id}`)**:
   - `page_heading("Run timeline", back=("/", "All runs"), meta=[f'<span class="mono">{run_id}</span>'])` bez ilustracji.
   - Sekcja `h2`: `Latest events` + `ui-count`.
   - `ui-card` z osią zdarzeń (`.ui-timeline`) w ujednoliconej palecie.
3. **Reviews (`/reviews`)**:
   - Zachowuje obecny układ, przepływ decyzji i ilustrację (`landscape="reviews"`), korzystając ze wspólnych klas/helperów `arondir/ui.py` i `arondir/ui.css`.
4. **Autoresearch list (`/autoresearch`)**:
   - `page_heading("Autoresearch", landscape="autoresearch", meta=[...])`.
   - 3 karty statystyk (`Jobs`, `Active / queued`, `With PR`).
   - Sekcja `h2`: `Jobs` + `ui-count` + link `Refresh`; lista w `ui-card` z kafelkiem ikony `.ui-mark`, tytułem, metadanymi z `·`, pigułką statusu, ID i opcjonalnym linkiem `View PR` z ikoną external.
   - Sekcja `h2`: `New Autoresearch Job` (gdy włączony zapis) w `ui-card` z ujednoliconymi polami formularza i przyciskiem `--pine`.
5. **Autoresearch detail (`/autoresearch/{job_id}`)**:
   - `page_heading("Autoresearch job", back=("/autoresearch", "All autoresearch jobs"), meta=[...])` (ID + status `.pill` + opcjonalny badge anulowania) bez ilustracji.
   - 3 karty statystyk (`Iterations`, `Metric`, `Kept`).
   - Sekcje `Summary` (`ui-card` z listą metadanych + formularze Cancel/Retry), `Diagnostics` (`.diag-box` w stylu `ui-card`, zachowujący dokładnie znaczniki wymagane przez testy), `Metric trend` (`ui-card` ze sparkline SVG używającym kolorów z `PALETTE`), `Experiments` (`ui-card` z responsywną tabelą i `.exp-diag`).
6. **MCP Sessions (`/mcp/sessions`)**:
   - `page_heading("MCP Sessions", landscape="mcp", meta=[...])`.
   - Bannery (błędy, nowo utworzony token statyczny z blokiem `.secret-box`).
   - Sekcja `Connect an MCP client` w `ui-card` (zachowując `>{endpoint}</code>` i rozwijane `<details>` dla Codex CLI).
   - Sekcja `Static token for clients without OAuth` w `ui-card` z ujednoliconymi polami i kartami wyboru scope/repo (`.ui-choice` z `:has(:checked)` w stylu kart radio z Reviews + wyróżnienie `jobs:merge`).
   - Sekcja `h2`: `Active & revoked sessions` + `ui-count` + lista w `ui-card` z kafelkiem ikony `.ui-mark`, statusem `.pill`, metadanymi i przyciskiem `Revoke`.
7. **OAuth Consent (`/oauth/consent`)**:
   - `page_heading("Authorize MCP Client", meta=[...])` bez ilustracji.
   - Pojedyncza `ui-card` z metadanymi klienta, kartami wyboru scope (`.ui-choice`), kontrolkami repozytoriów oraz przyciskami `Approve access` (primary `--pine`) i `Deny` (secondary).
8. **Sign in (`/login`)**:
   - Wyśrodkowana karta (`max-width: 440px`) z czystym nagłówkiem `Sign in`, opcjonalnym bannerem błędu, polem hasła i przyciskiem `--pine`.
9. **Strony błędów**:
   - Spójny nagłówek bez ilustracji + link powrotny + `.banner.error` wewnątrz `render_page`.
10. **Alerty e-mail (`arondir/email_template.py`)**:
    - Wykorzystuje `PALETTE` z `arondir.ui`: tło zewnętrzne `bg` (`#f6f8f5`), karta `paper` (`#ffffff`), obramowanie `rule` (`#dce5de`), nagłówek `header_bg` (`#113a31`) ze złotą linią `accent_gold` (`#e9bb71`), tekst `ink` (`#173a30`), etykiety `quiet` (`#587067`), akcenty statusowe `pine` (`#196249`), `warn_fg` (`#85520b`), `danger_fg` (`#983b26`), font treści spójny z systemowym sans + nagłówek `Georgia, serif`.

### 5. Wytyczne i egzekwowanie spójności

- **`docs/ui-guidelines.md`** (po polsku, z przykładami gotowymi do użycia):
  - Zasada jednego źródła prawdy (`arondir/ui.py` + `arondir/ui.css` + `PALETTE`).
  - Pełna tabela tokenów CSS/PALETTE i zakaz hardcodowania kolorów poza `ui.css` i `PALETTE`.
  - Katalog komponentów (shell, `page_heading`, `section_heading`, `ui-card`, `ui-stats`, `ui-row`, `ui-mark`, `.pill`, `.ui-choice`, przyciski, bannery, tabele, `<details>`, ikony SVG).
  - Zasady ilustracji nagłówkowych (`420×133`, tylko główne zakładki, gradient `#f6f8f5`, unikalne ID w `<defs>`).
  - Ograniczenia CSP i zero-JS, dostępność (`focus-visible`, `aria-current="page"`, kontrast), responsywność (`900/820/680/410px`) i reguły dla szablonu e-mail.
  - Krótka checklista „Jak dodać nową podstronę lub komponent”.
- **`AGENTS.md`** (w katalogu głównym repozytorium):
  - Krótkie, twarde reguły projektowe automatycznie widoczne dla agentów AI: wszystkie widoki HTML przechodzą przez `arondir/ui.py` + `arondir/ui.css`, kolory i komponenty wyłącznie z systemu UI, pełne szczegóły w `docs/ui-guidelines.md`, obowiązkowe uruchomienie testów spójności i weryfikacja wizualna po zmianach UI.
- **`CONTRIBUTING.md`**:
  - Wzmianka odsyłająca do `docs/ui-guidelines.md` przy zmianach w UI/mailach.
- **`tests/test_ui_consistency.py`**:
  - Weryfikuje na wszystkich trasach (`/`, `/runs/{id}`, `/reviews`, `/autoresearch`, `/autoresearch/{id}`, `/mcp/sessions`, `/oauth/consent`, `/login`, strony błędów):
    - dokładnie jeden blok `<style>` identyczny z `arondir.ui.STYLE`,
    - brak starych kolorów pergaminowych (`#f4f4ed`, `#fffefa`, `#e9e2d2`, `#faf5e8`),
    - poprawny `aria-current="page"` na każdej głównej zakładce,
    - obecność przycisku `Log out` na wszystkich zalogowanych stronach przy włączonym `admin_password`,
    - różne i poprawne ilustracje SVG na 4 głównych zakładkach oraz brak ilustracji na stronach detali i `/login`,
    - spójność kolorów w `email_template.render_alert(...)` z `arondir.ui.PALETTE`,
    - brak rozjazdu między `PALETTE` a zmiennymi CSS w `arondir/ui.css`.

## Co pozostaje po stronie implementacji

- Dokładne ścieżki wektorowe SVG trzech nowych krajobrazów (`activity`, `autoresearch`, `mcp`) w ramach ustalonego `viewBox="0 0 420 133"`, palety i lewego wygaszania.
- Dokładne sygnatury funkcji pomocniczych w `arondir/ui.py` (z zachowaniem kontraktu `render_page`, `PALETTE`, `STYLE`, `icon`, `page_heading`, `section_heading`, `status_pill`, `count_badge`).
- Drobne korekty odstępów i wyrównań wyłapane podczas weryfikacji na zrzutach ekranu (desktop i mobile).
