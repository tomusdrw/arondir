# Wytyczne projektowe Arondir (AGENTS.md)

## System UI — obowiązkowe zasady

Wszystkie widoki HTML i alerty e-mail w Arondir korzystają z **jednego wspólnego systemu UI**. Przed każdą zmianą widoku przeczytaj [docs/ui-guidelines.md](docs/ui-guidelines.md).

1. **Jedno źródło prawdy:**
   - Layout, nawigacja, tokeny kolorystyczne (`PALETTE`), ikony SVG i helpery komponentów żyją w `arondir/ui.py`.
   - Wszystkie style webowe żyją wyłącznie w `arondir/ui.css` i są wstrzykiwane inline w `<style>` przez `arondir.ui.render_page(...)`.
   - Nie tworzymy osobnych arkuszy CSS dla podstron, nie doklejamy per-page bloków `<style>` i nie używamy ad-hoc `style="..."` w widokach webowych.
2. **Kolory i tokeny:**
   - W CSS używaj wyłącznie zmiennych z `:root` w `arondir/ui.css`.
   - W kodzie Pythona (wykresy SVG, `arondir/email_template.py`) importuj kolory wyłącznie z `arondir.ui.PALETTE`.
   - Zmieniając kolor lub komponent, rób to w `arondir/ui.css` / `arondir/ui.py`, tak aby zmiana automatycznie objęła cały projekt.
3. **Spójność nawigacji i ilustracji:**
   - Każda zalogowana podstrona musi mieć spójny pasek nawigacji, `aria-current="page"` na aktywnej zakładce oraz przycisk `Log out` gdy włączony jest `admin_password`.
   - Strona `/login` nie wyświetla zakładek chronionych ani przycisku `Log out`.
   - Główne zakładki używają spójnych krajobrazów `arondir/landscape-*.svg` (`420×133`, zanikanie `#f6f8f5`, unikalne prefiksy ID); strony detali, formularz logowania, zgoda OAuth i błędy używają czystego nagłówka bez ilustracji.
4. **Interaktywny panel i ścisłe CSP:**
   - Lokalny JavaScript jest dozwolony. Wspólne skrypty dołączaj przez `arondir/ui.py`. Nie dodawaj zewnętrznych fontów ani arkuszy CSS.
   - Odświeżaj dane w tle, zachowując pozycję czytania, otwarte szczegóły i treść formularzy. Korzystaj ze wspólnego mechanizmu w `arondir/refresh.js`.
   - Rozszerzaj `STRICT_CSP` i `FORM_CSP_HEADER` tylko tam, gdzie potrzeba, o hashe zaufanych skryptów i połączenia z tym samym serwerem. Nie dodawaj `form-action 'self'` na `/oauth/consent`.
5. **Weryfikacja obowiązkowa po zmianach UI:**
   - Uruchom `uv run pytest -q` (w tym `tests/test_ui_consistency.py`).
   - Przy dodaniu nowej trasy HTML dopisz ją do testu spójności w `tests/test_ui_consistency.py`.
   - Zweryfikuj wizualnie zmienione widoki na desktopie i mobile.
