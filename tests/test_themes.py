"""Themes: the saved setting reaches the page, the manifest and the icons, and the palettes stay in step."""
import re

import pytest
from conftest import client

from server import app as app_module
from server.app import APP_ICONS, THEME_BG, WEB_DIR


def css():
    return (WEB_DIR / "style.css").read_text(encoding="utf-8")


def rgb_hex(triplet):
    return "#" + "".join(f"{int(x):02x}" for x in triplet.split())


def block(text, selector):
    """The --custom: value declarations of one rule in style.css."""
    body = re.search(re.escape(selector) + r" \{(.*?)\n\s*\}", text, re.S).group(1)
    return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", body))


def palette(theme, mode):
    """Every colour variable for a theme and mode, resolved to #rrggbb the way the cascade in style.css does."""
    text = css()
    v = block(text, ":root")
    if mode == "light":
        v |= block(text, ':root[data-mode="light"]')
    if theme != "matcha":
        v |= block(text, f':root[data-theme="{theme}"]')
        if mode == "light":
            v |= block(text, f':root[data-theme="{theme}"][data-mode="light"]')

    def resolve(value):
        value = value.strip()
        if m := re.fullmatch(r"rgb\(var\((--[\w-]+)\)\)", value):
            return rgb_hex(v[m.group(1)])
        if m := re.fullmatch(r"var\((--[\w-]+)\)", value):
            return resolve(v[m.group(1)])
        return value

    return {k: resolve(x) for k, x in v.items() if not k.endswith("-rgb")}


def contrast(a, b):
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= .03928 else ((x + .055) / 1.055) ** 2.4 for x in c]
        return .2126 * c[0] + .7152 * c[1] + .0722 * c[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + .05) / (lo + .05)


@pytest.mark.parametrize("mode", ["light", "dark"])
@pytest.mark.parametrize("theme", list(THEME_BG))
def test_contrast_meets_wcag_aa(theme, mode):
    """Text colours need 4.5:1 on every solid surface (page, card, inputs); the accent needs 3:1 where it marks
    something without text (the calorie ring, focus rings). The in-page audit also covered the glass layers."""
    p = palette(theme, mode)
    surfaces = [p["--bg"], p["--card"], p["--card-2"]]
    problems = []
    for fg in ("--text", "--dim", "--accent-text", "--over", "--warn",
               "--protein-text", "--carbs-text", "--fat-text", "--water-text"):
        for bg in surfaces:
            if (r := contrast(p[fg], bg)) < 4.5:
                problems.append(f"{fg} {p[fg]} on {bg}: {r:.2f}")
    if (r := contrast(p["--accent-ink"], p["--accent"])) < 4.5:
        problems.append(f"--accent-ink on --accent: {r:.2f}")
    for bg in surfaces:
        if (r := contrast(p["--accent"], bg)) < 3:
            problems.append(f"--accent {p['--accent']} on {bg}: {r:.2f}")
    assert not problems, f"{theme}/{mode}: " + "; ".join(problems)


def test_every_theme_has_both_palettes_and_matching_bg():
    text = css()
    for theme, (dark, light) in THEME_BG.items():
        if theme == "matcha":
            dark_block = re.search(r":root \{(.*?)\n\}", text, re.S).group(1)
            light_block = re.search(r':root\[data-mode="light"\] \{(.*?)\}', text, re.S).group(1)
        else:
            dark_block = re.search(rf':root\[data-theme="{theme}"\] \{{(.*?)\}}', text, re.S).group(1)
            light_block = re.search(rf':root\[data-theme="{theme}"\]\[data-mode="light"\] \{{(.*?)\}}', text, re.S).group(1)
            # The light palette when the phone is in light mode on Auto must be the same as when chosen.
            auto_block = re.search(rf':root\[data-theme="{theme}"\]:not\(\[data-mode="dark"\]\) \{{(.*?)\}}', text, re.S).group(1)
            assert auto_block.split() == light_block.split(), theme
        for block, want in ((dark_block, dark), (light_block, light)):
            assert rgb_hex(re.search(r"--bg-rgb: ([\d ]+);", block).group(1)) == want, theme
            for var in ("--card-rgb", "--card-2-rgb", "--line", "--text", "--dim", "--accent", "--accent-ink",
                        "--accent-text", "--over"):
                assert var + ":" in block, (theme, var)


def test_icons_exist_for_every_choice():
    for icon in APP_ICONS:
        suffix = app_module.icon_suffix(icon)
        for name in (f"icon{suffix}-192.png", f"icon{suffix}-512.png", f"apple-touch-icon{suffix}.png"):
            assert (WEB_DIR / name).is_file(), name


@pytest.fixture
def theo(admin):
    code = admin.post("/api/admin/invites").json()["code"]
    c = client()
    r = c.post("/api/auth/register", json={"username": "theo", "password": "theo-password", "invite": code})
    assert r.status_code == 200, r.text
    return c


def test_theme_settings_saved_and_written_into_page(theo):
    c = theo
    page = c.get("/").text
    assert 'data-theme="matcha" data-mode="auto"' in page
    assert 'media="(prefers-color-scheme: light)"' in page and "#f3f5f1" in page

    s = c.put("/api/settings", json={"theme": "lavender", "appearance": "dark", "app_icon": "apricot"}).json()
    assert (s["theme"], s["appearance"], s["app_icon"]) == ("lavender", "dark", "apricot")
    page = c.get("/").text
    assert 'data-theme="lavender" data-mode="dark"' in page
    assert '<meta name="theme-color" content="#13111a">' in page
    assert 'href="/apple-touch-icon-apricot.png"' in page
    assert "/manifest.webmanifest?icon=apricot&amp;theme=lavender&amp;mode=dark" in page

    assert c.put("/api/settings", json={"theme": "neon"}).status_code == 422
    assert c.put("/api/settings", json={"appearance": "dim"}).status_code == 422


def test_manifest_follows_icon_and_theme():
    m = client().get("/manifest.webmanifest", params={"icon": "oat", "theme": "oat", "mode": "light"}).json()
    assert {i["src"] for i in m["icons"]} == {"/icon-oat-192.png", "/icon-oat-512.png"}
    assert m["theme_color"] == m["background_color"] == "#f6f0e4"
    m = client().get("/manifest.webmanifest", params={"icon": "../../etc", "theme": "nope"}).json()
    assert {i["src"] for i in m["icons"]} == {"/icon-192.png", "/icon-512.png"}
    assert m["theme_color"] == "#0e110f"
