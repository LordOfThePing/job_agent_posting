"""Open the persistent Chromium profile and wait so you can log in.

Run once (or whenever a site logs you out):

    python login.py

It opens Chromium at LinkedIn's login page using the same `.pw-profile/`
that `apply_loop.py` uses. Log in, open any tabs you also want persisted
(Indeed, Workana), then press Enter in this terminal to save and close.
"""

from __future__ import annotations

from browser import browser


def main() -> None:
    with browser() as page:
        page.goto("https://www.linkedin.com/login")
        print("\nLog in to LinkedIn (and any other sites you want: Indeed, Workana).")
        print("Press Enter here when done. The Chrome window will stay open;")
        print("we just detach. Cookies are saved in .chrome-profile/.")
        input()


if __name__ == "__main__":
    main()
