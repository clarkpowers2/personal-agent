from src.browser import Browser


def test_headless_example_com_png_over_10kb():
    b = Browser("/usr/bin/chromium")
    try:
        b.goto("https://example.com")
        png = b.screenshot()
    finally:
        b.close()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 10 * 1024
