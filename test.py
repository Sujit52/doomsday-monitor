from playwright.sync_api import sync_playwright

URL = (
    "https://in.bookmyshow.com/movies/kharagpur/"
    "avengers-doomsday/buytickets/ET00526347/20261217"
    "?etCodes=ET00526347&language=hindi"
    "&refEventCode=ET00526347"
)

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)

    try:
        page = browser.new_page()

        print("Opening BookMyShow...", flush=True)

        response = page.goto(
            URL,
            wait_until="domcontentloaded",
            timeout=60000
        )

        status = response.status if response else None

        print("HTTP STATUS:", status)
        print("PAGE TITLE:", page.title())

        if status in (401, 403, 429):
            print("ACCESS RESTRICTED - TEST STOPPED")
        elif status == 200:
            page.wait_for_timeout(5000)

            print("PAGE CONTENT:")
            print(page.locator("body").inner_text()[:5000])

            print("TEST COMPLETED")
        else:
            print("UNEXPECTED RESPONSE")

    finally:
        browser.close()
