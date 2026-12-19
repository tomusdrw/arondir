"""Regression tests for the unified Arondir UI system and design tokens."""

import re


def test_palette_matches_ui_css_tokens():
    from arondir import ui

    assert ui.PALETTE
    for key, value in ui.PALETTE.items():
        css_var = f"--{key.replace('_', '-')}"
        match = re.search(rf"{re.escape(css_var)}\s*:\s*([^;]+);", ui.STYLE)
        assert match is not None, f"Missing CSS variable {css_var} in arondir/ui.css"
        assert match.group(1).strip().lower() == value.lower(), (
            f"CSS variable {css_var}={match.group(1).strip()!r} != PALETTE[{key!r}]={value!r}"
        )


def test_landscapes_share_canvas_fade_and_unique_ids():
    from arondir import ui

    expected = {"activity", "reviews", "autoresearch", "mcp"}
    assert set(ui.LANDSCAPES) == expected

    seen_ids: dict[str, str] = {}
    for name, svg in ui.LANDSCAPES.items():
        assert 'viewBox="0 0 420 133"' in svg, f"{name} landscape must use 420x133 viewBox"
        assert 'class="ui-landscape"' in svg, f"{name} landscape must use .ui-landscape class"
        assert 'aria-hidden="true"' in svg, f"{name} landscape must be decorative (aria-hidden)"
        assert ui.PALETTE["bg"] in svg.lower(), f"{name} landscape must fade into --bg ({ui.PALETTE['bg']})"
        ids = re.findall(r'\bid="([^"]+)"', svg)
        assert ids, f"{name} landscape should define reusable SVG defs"
        for svg_id in ids:
            assert svg_id not in seen_ids, f"Duplicate SVG id {svg_id!r} in {name} and {seen_ids[svg_id]}"
            seen_ids[svg_id] = name


def test_render_page_shell_nav_active_logout_and_escaping():
    from arondir import ui

    nav = [("Activity", "/"), ("Reviews", "/reviews"), ("Autoresearch", "/autoresearch"), ("MCP Sessions", "/mcp/sessions")]
    page = ui.render_page(
        "Reviews <script>",
        ui.page_heading("Reviews <script>", landscape="reviews", back=("/", "All <runs>"))
        + ui.section_heading("Queue <tag>", count=3)
        + ui.status_pill("Attention <x>", "attention"),
        nav_links=nav,
        active_href="/reviews",
        refresh_seconds=15,
        show_logout=True,
    )
    assert f"<style>{ui.STYLE}</style>" in page
    assert "<script>" not in page
    assert "Reviews &lt;script&gt;" in page
    assert "All &lt;runs&gt;" in page
    assert "Queue &lt;tag&gt;" in page
    assert "Attention &lt;x&gt;" in page
    assert '<a href="/reviews" class="active" aria-current="page">Reviews</a>' in page
    assert page.count('aria-current="page"') == 1
    assert 'action="/logout"' in page
    assert '<meta http-equiv="refresh" content="15">' in page

    login_page = ui.render_page(
        "Sign in",
        ui.page_heading("Sign in"),
        nav_links=None,
        show_logout=False,
        main_class="ui-main-narrow",
    )
    assert 'action="/logout"' not in login_page
    assert "<nav" not in login_page
    assert '<main class="ui-main-narrow">' in login_page
