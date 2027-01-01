# Wytyczne UI Arondira

Ten dokument jest kanonicznym przewodnikiem po systemie UI projektu Arondir. Każda nowa podstrona, modyfikacja widoku lub zmiana szablonu e-mail musi korzystać z opisanego tu wspólnego systemu — tak aby zmiany stylów i komponentów aplikowały się globalnie w całym projekcie.

## 1. Jedno źródło prawdy

- `arondir/ui.py` — jedyny shell HTML (`render_page`), słownik tokenów kolorystycznych (`PALETTE`), rejestr ikon SVG (`icon`), ładowanie ilustracji nagłówkowych (`LANDSCAPES`), formatowanie czasów i etykiet (`format_time`, `humanize_label`), kolorowanie składni TOML (`highlight_toml`, `highlight_toml_lines`, używane też przez `render_markdown` dla bloków `toml`) oraz helpery komponentów (`page_heading`, `section_heading`, `status_pill`, `count_badge`, `escape`).
- `arondir/ui.css` — jedyny arkusz CSS dla wszystkich podstron webowych, wstrzykiwany inline w `<style>` przez `render_page`.
- `arondir/refresh.js` — obsługuje ręczne i automatyczne odświeżanie danych w miejscu oraz synchronizację nakładki kolorowania TOML w edytorze `/config` (`#config-highlight`).
- `arondir/landscape-*.svg` — seria 7 spójnych krajobrazów SVG (`420×133`) przypisanych do głównych zakładek (`queue` → Tasks, `activity` → Monitoring, `chat`, `reviews`, `autoresearch`, `mcp`, `config`).

### Zasady twarde

1. **Zero per-page arkuszy CSS i zero ad-hoc `style="..."` w widokach webowych.** Nowe style dopisuj wyłącznie do `arondir/ui.css`, korzystając ze zmiennych CSS w `:root`.
2. **Zero hardcodowanych kolorów w Pythonie.** Jeśli wykres SVG lub szablon e-mail (`arondir/email_template.py`) potrzebuje koloru, importuje go z `arondir.ui.PALETTE`.
3. **Każdy klucz w `PALETTE` ma 1:1 odpowiadającą zmienną CSS w `arondir/ui.css`** (`ok_fg` ↔ `--ok-fg`). Spójność pilnowana jest automatycznie w `tests/test_ui_consistency.py`.
4. **Każdy widok HTML przechodzi przez `arondir.ui.render_page(...)`** (bezpośrednio lub przez cienki wrapper `_html_page` / `_page_shell` ustawiający nagłówki HTTP i CSP).
5. **Interaktywność.** Stosuj natywne kontrolki HTML i CSS (`<details>`, `:has(:checked)`) oraz lokalny JavaScript dołączany przez `render_page`. Nie dodawaj zewnętrznych fontów ani arkuszy CSS.

## 2. Tokeny kolorystyczne (`PALETTE` / `:root`)

| Zmienna CSS | Klucz `PALETTE` | Wartość | Zastosowanie |
|---|---|---|---|
| `--bg` | `bg` | `#f6f8f5` | Tło strony i zewnętrzne tło maili |
| `--paper` | `paper` | `#ffffff` | Karty, formularze, kafelki statystyk |
| `--surface-subtle` | `surface_subtle` | `#f8faf8` | Hover wierszy, nagłówki tabel, bloki kodu |
| `--ink` | `ink` | `#173a30` | Tekst główny |
| `--quiet` | `quiet` | `#587067` | Metadane, opisy, etykiety pomocnicze |
| `--rule` | `rule` | `#dce5de` | Obramowania kart i separatory wierszy |
| `--rule-strong` | `rule_strong` | `#d4dfd6` | Separator nagłówka strony, ramki inputów |
| `--pine` | `pine` | `#196249` | Główny akcent, linki, przycisk primary |
| `--pine-hover` | `pine_hover` | `#104c38` | Hover przycisku primary |
| `--pine-border` | `pine_border` | `#175941` | Obramowanie przycisku primary |
| `--mint` | `mint` | `#eff8f2` | Tło aktywnej karty wyboru i bannera sukcesu |
| `--mint-soft` | `mint_soft` | `#edf4ef` | Tło kafelka ikony (`.ui-mark`) i inline `<code>` |
| `--header-bg` | `header_bg` | `#113a31` | Pasek górny web i nagłówek e-maila |
| `--header-ink` | `header_ink` | `#fff9e9` | Nazwa marki w nagłówku |
| `--header-nav` | `header_nav` | `#c9dcd4` | Nieaktywne linki nawigacji |
| `--accent-gold` | `accent_gold` | `#e9bb71` | Podkreślenie aktywnej zakładki i akcent maila |
| `--focus` | `focus` | `#c08026` | Pierścień `:focus-visible` (`3px solid`) |
| `--ok-bg` / `--ok-fg` | `ok_bg` / `ok_fg` | `#eaf5ee` / `#245d45` | Statusy pozytywne (Finished, Active, Watching, Keep) |
| `--info-bg` / `--info-fg` | `info_bg` / `info_fg` | `#e8f1ff` / `#295e9a` | Statusy w toku (Reviewing, Researching, Queued) |
| `--warn-bg` / `--warn-fg` | `warn_bg` / `warn_fg` | `#fff3da` / `#85520b` | Oczekiwanie / ostrzeżenie (Delayed, Decision needed) |
| `--danger-bg` / `--danger-fg` | `danger_bg` / `danger_fg` | `#fbe8e0` / `#983b26` | Błąd / akcja destrukcyjna (Attention, Blocked, Failed) |
| `--muted-bg` / `--muted-fg` | `muted_bg` / `muted_fg` | `#e4ede6` / `#446458` | Liczniki sekcji (`.ui-count`), statusy neutralne |

## 3. Typografia i geometria

- **Treść:** `14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif`.
- **Nagłówki `h1` i marka `.brand`:** `Georgia, serif` (`h1` `41px` desktop / `36px` tablet, `letter-spacing: -1.6px`).
- **Nagłówki sekcji `h2`:** `17px`, `font-weight: 650`, układ `flex` z licznikiem `.ui-count` i opcjonalną akcją po prawej (`.ui-refresh`).
- **Karty `.ui-card`:** białe tło `var(--paper)`, ramka `1px solid var(--rule)`, zaokrąglenie `14px`, delikatny cień `0 2px 4px #16392f05, 0 1px 1px #16392f04`.
- **Szerokość kontenera:** `max-width: 1020px` (standard), `max-width: 1600px` (szeroki edytor `/config` z `.config-layout`) lub `max-width: 480px` (`main_class="ui-main-narrow"` np. dla `/login`).

## 4. Katalog komponentów

- **Shell i nawigacja (`render_page`)**:
  - Aktywna zakładka dostaje `class="active" aria-current="page"`.
  - Gdy włączona jest autoryzacja admina, na każdej zalogowanej stronie przekazuj `show_logout=True`. Na stronach niezalogowanych (`/login`) przekazuj `nav_links=None, show_logout=False`.
- **Nagłówek strony (`page_heading`)**:
  - Główne zakładki przekazują `landscape="activity" | "queue" | "chat" | "reviews" | "autoresearch" | "mcp" | "config"` oraz `meta_html` (pasek z ikoną i separatorami `·`).
  - Podstrony detali (`/runs/{id}`, `/chat/{id}`, `/autoresearch/{id}`), `/oauth/consent`, `/login` i strony błędów używają `page_heading` bez ilustracji (`landscape=None`) oraz opcjonalnego `back=(href, label)`.
- **Nagłówek sekcji (`section_heading`)**: `section_heading("Jobs", count=len(jobs), action_html=refresh_link)`.
- **Statystyki (`.ui-stats` / `.ui-stat`)**: siatka 3 kolumn (1 kolumna poniżej `680px`), opcjonalny akcent górny `.ui-stat-warn` / `.ui-stat-danger`.
- **Listy i wiersze (`.ui-card` + `.ui-row.ui-list-row`)**: kafelek ikony `.ui-mark` (`38×38`, `border-radius: 11px`), `.ui-info` (`.ui-title` + `.ui-meta`), prawa kolumna `.ui-side` (`.pill` + czas/akcja) i opcjonalny chevron `.ui-row-chevron` (`.ui-row-nav`). Wiersze z dodatkowym linkiem bocznym używają wzorca stretched-link (`.ui-row-link` + `.ui-row-action`), aby klikalny był cały wiersz.
- **Czas i etykiety**: zamiast surowych znaczników ISO i surowych enumów `snake_case` używaj `ui.format_time(...)` (`<time datetime="..." title="...">5m ago</time>`) i `ui.humanize_label(...)`.
- **Linki źródłowe GitHub (`.ui-source-link`)**: do linków PR, issue, repozytoriów i commitów używaj wspólnej klasy `.ui-source-link` (inline-flex z `icon("external")` i `rel="noopener noreferrer"`). URL-e PR i issue waliduj i kanonizuj przez `dashboard_runs.source_for_url(repo, value)`. Wewnątrz wierszy `.ui-row-link` dodawaj też `ui-row-action`, aby nakładka tytułu nie przechwytywała kliknięć.
- **Pigułki statusów (`status_pill`)**: `.pill` (domyślna zielona), `.open` / `.reviewing`, `.delayed` / `.warn`, `.attention` / `.blocked`, `.muted` / `.ignored`. Każda dziedzina (np. statusy eksperymentów `keep`/`discard`/`crash`) musi jawnie mapować swoje stany.
- **Karty wyboru radio/checkbox (`.ui-choice`)**: używane zarówno w decyzjach Reviews, jak i w wyborze scope/repozytoriów MCP/OAuth; wspierają `.high-privilege` i `.disabled`.
- **Przyciski**: domyślny (`--pine`), `.ui-btn-secondary`, `.ui-btn-danger` / `.btn-danger`, `.ui-btn-text` (tekstowa akcja drugorzędna).
- **Bannery**: `.banner.token` (sukces/kolejka/token), `.banner.notice` (ostrzeżenie), `.banner.error` (błąd z `role="alert"`). Błędy walidacji i konfliktów formularzy HTML (`400`/`409`) powinny ponownie renderować ten sam widok z `.banner.error`, zachowanymi danymi użytkownika i `refresh_seconds=0` zamiast przechodzić na osobny komunikat tekstowy lub stronę błędu.
- **Diagnostyka i tabele**: `.diag-box` + `pre.diag`, `.exp-diag`, `.table-wrap > table`.
- **Ikony (`icon(name)`)**: wspólny zestaw ikon stroke `24×24`, `stroke-width="1.8"`, `aria-hidden="true"`. Nowe ikony dopisuj do `_ICONS` w `arondir/ui.py`.

### Odświeżanie danych w tle

1. Użyj `ui.refresh_link(...)` do ręcznego odświeżania bieżącego widoku. Dla automatycznych odczytów ustaw `refresh_seconds`, a po zakończeniu zadania ustaw `0`. Zapis i inne operacje zmieniające stan pozostają zwykłymi formularzami.
2. Przekaż `fragment=_is_refresh(request)` do renderera. Dla nagłówka `X-Arondir-Refresh: 1` zwróć tylko `<main>` z aktualnym interwałem. Zachowaj autoryzację, ochronę CSRF i `Cache-Control: no-store`.
3. Aby ręcznie aktualizować tylko część widoku, umieść kontrolkę w elemencie z unikalnym `id` i atrybutem `data-refresh-scope`. W obu odpowiedziach musi istnieć ten sam element. Przykładowo `#config-agent` obejmuje historię i jej kursor, a wersja pliku pozostaje przy edytorze.
4. Grupy i wiersze, które mogą zmieniać kolejność, potrzebują stabilnego identyfikatora. Użyj `id` unikalnego w dokumencie lub `data-key` unikalnego w obrębie tego samego rodzica. Atrybut `data-preserve` zachowuje treść dopasowanego elementu, np. niewysłane pytanie w Config. Atrybut `data-preserve-poll` chroni pola edytora i ich rewizję podczas automatycznego oraz nie-resetującego odświeżania; nadpisuje je dopiero link z `data-reload-draft` (np. **Reload file**).
5. Uruchom `uv run pytest -q tests/test_dashboard.py -k browser` z dostępnym Chromium lub Chrome. Sprawdź, czy testy wykonały się na koncie bez uprawnień roota. Dodaj przypadek z otwartym wierszem lub wpisanym tekstem, jeśli zmieniasz zachowanie formularza.

## 5. Ilustracje krajobrazowe (`landscape-*.svg`)

Dodając nową główną zakładkę, stwórz pasującą ilustrację `arondir/landscape-<slug>.svg`:
- `viewBox="0 0 420 133"`, `class="ui-landscape"`, `aria-hidden="true"`.
- Paleta wyłącznie z warstw lasu (`#dce8df`, `#bdd5c8`, `#9abfaf`, `#739e8c`, `#548773`, `#427965`, `#376e5d`, `#205444`, `#1d5143`, akcent `#f3d9a2`).
- Ostatnia warstwa: prostokąt `M0 0h178v133H0Z` z gradientem z `#f6f8f5` (100%) do `#f6f8f5` (0%), aby tekst po lewej zawsze miał idealny kontrast.
- Wszystkie `id="..."` wewnątrz `<defs>` muszą mieć unikalny prefiks pliku (np. `mcp-fade`, `mcp-pine`).
- Zarejestruj nowy klucz w `LANDSCAPES` w `arondir/ui.py` (`pyproject.toml` obejmuje automatycznie `landscape-*.svg`).

## 6. Bezpieczeństwo, CSP i dostępność

- **CSP** opiera się na `STRICT_CSP` i `FORM_CSP_HEADER`. Widoki interaktywne dopuszczają konkretne skrypty przez hash SHA-256 i połączenia przez `connect-src 'self'`. Logowanie i zgoda OAuth zachowują dotychczasowe zasady. Na `/oauth/consent` pomijaj `form-action 'self'` ze względu na przekierowanie do zewnętrznego `redirect_uri`.
- **Escaping**: wszystkie wartości pochodzące z GitHuba, logów workera, parametrów URL lub formularzy muszą przejść przez `arondir.ui.escape(...)`.
- **Dostępność**: nie usuwaj `:focus-visible`, `aria-current="page"`, `role="alert"` / `role="status"` ani `aria-hidden="true"` na dekoracyjnych SVG.
- **Responsywność**: weryfikuj widoki przynajmniej dla `1280×900` (desktop) i `390×844` (mobile) — brak poziomego scrolla strony.

## 7. Alerty e-mail (`arondir/email_template.py`)

Klienci pocztowi wymagają tabelowego layoutu i stylów inline, ale paleta i typografia pochodzą z `arondir.ui.PALETTE`:
- tło zewnętrzne `bg`, karta `paper` z obramowaniem `rule`, pasek nagłówkowy `header_bg` z akcentem `accent_gold`, tekst `ink` / `quiet`, akcenty statusów `pine` / `warn_fg` / `danger_fg`.
- Wewnątrz atrybutów `style="..."` nazwy fontów ze spacjami zapisuj w apostrofach (`'Segoe UI'`), nigdy w podwójnych cudzysłowach.

## 8. Checklista przy dodawaniu nowej podstrony lub zmianie UI

1. Użyj `arondir.ui.render_page` oraz helperów `page_heading`, `section_heading`, `status_pill`, `icon`.
2. Użyj wyłącznie klas i zmiennych z `arondir/ui.css`; nie dodawaj nowych bloków `<style>` ani hardcodowanych kolorów.
3. Zaktualizuj lub dodaj test w `tests/test_ui_consistency.py` obejmujący nową trasę.
4. Uruchom `uv run pytest -q`.
5. Zweryfikuj wygląd zmienionego widoku na zrzutach desktop i mobile.
